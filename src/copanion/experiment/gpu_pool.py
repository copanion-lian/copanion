"""Work-stealing GPU pool scheduler for experiment sweeps.

A single, correct, standard-library-only scheduler that keeps every visible
GPU busy for the whole sweep. Generated matrix/sweep launchers should call
:func:`gpu_pool_map` instead of hand-rolling orchestration, which is the
recurring source of two idle-GPU bugs:

* **Fake parallelism** — a blocking ``subprocess.run`` inside a loop that
  rotates ``CUDA_VISIBLE_DEVICES``. ``subprocess.run`` blocks, so only one GPU
  is ever busy.
* **Fixed waves / barrier** — launch a batch of children, wait for *all* of
  them, then start the next batch. The slowest child in each wave idles every
  other GPU until the wave ends.

:func:`gpu_pool_map` avoids both: it launches children concurrently, binds each
to a distinct GPU via ``CUDA_VISIBLE_DEVICES``, and **refills a freed GPU with
the next pending job as soon as any single child exits** (dynamic
work-stealing). It also enforces a per-job timeout with process-group cleanup
and writes an atomic, machine-readable ``progress.json``.

**Scope — local GPUs only.** This schedules processes on the GPUs of the
*local* machine and is meaningless for remote batch clusters (Slurm, PBS/Torque,
LSF, Kubernetes, cloud batch): there the cluster scheduler owns GPU placement,
``CUDA_VISIBLE_DEVICES`` is set inside the allocation (not by the submitter),
and concurrency is bounded by queue/fair-share rather than local device count.
For those, submit jobs with the native tool (``sbatch``/``qsub``/``bsub``/
``kubectl``) — preferably a job array or dependency graph — and poll job state
(``squeue``/``sacct``, ``qstat``, ``bjobs``, ``kubectl get``) to completion; do
NOT cap concurrency at the local GPU count or set ``CUDA_VISIBLE_DEVICES``
yourself.

Design constraints (keep this file trivially vendorable):

* Standard library only — no third-party or Copanion imports.
* No global state; safe to call repeatedly.
* POSIX-first process-group kill, with a portable fallback.

Usage (import)::

    from copanion.experiment.gpu_pool import gpu_pool_map

    jobs = [
        {"name": f"cfg{i}", "argv": ["python", "train.py", "--config", str(i)]}
        for i in range(8)
    ]
    results = gpu_pool_map(
        jobs,
        num_gpus=None,                 # auto-detect
        per_job_timeout=3600,
        progress_path="progress.json",
        results_path="results.jsonl",
        log_dir="logs",
    )

Usage (CLI)::

    python -m copanion.experiment.gpu_pool \
        --matrix matrix.json --timeout 3600 \
        --progress progress.json --results results.jsonl --log-dir logs

where ``matrix.json`` is a JSON list of argv lists or job objects
``{"name": ..., "argv": [...], "extra_env": {...}, "cwd": ...}``.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Union

__all__ = ["JobResult", "discover_gpu_ids", "gpu_pool_map"]


# ── Job / result types ─────────────────────────────────────────────────

# A job is either a bare argv list or a dict with an "argv" key plus
# optional "name", "extra_env", and "cwd".
Job = Union[Sequence[str], Mapping[str, Any]]


@dataclass
class JobResult:
    """Outcome of one child process."""

    name: str
    argv: List[str]
    gpu: str
    returncode: Optional[int]
    elapsed_s: float
    timed_out: bool = False
    error: Optional[str] = None
    log_path: Optional[str] = None

    @property
    def ok(self) -> bool:
        return (not self.timed_out) and self.returncode == 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class _Active:
    proc: subprocess.Popen
    gpu: str
    name: str
    argv: List[str]
    start: float
    log_handle: Optional[Any] = None
    log_path: Optional[str] = None


# ── GPU discovery ──────────────────────────────────────────────────────


def discover_gpu_ids() -> List[str]:
    """Return the list of GPU ids the scheduler may use.

    Resolution order:
      1. ``CUDA_VISIBLE_DEVICES`` in the environment (honours an admin/user
         restriction; these are the physical ids a child may re-select).
      2. ``nvidia-smi --query-gpu=index`` if available.
      3. ``["0"]`` — assume a single device rather than failing.
    """
    cvd = os.environ.get("CUDA_VISIBLE_DEVICES")
    if cvd is not None and cvd.strip() != "":
        ids = [tok.strip() for tok in cvd.split(",") if tok.strip() != ""]
        if ids:
            return ids
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        ids = [line.strip() for line in out.stdout.splitlines() if line.strip()]
        if ids:
            return ids
    except Exception:
        pass
    return ["0"]


def _resolve_gpu_ids(
    num_gpus: Optional[int], gpu_ids: Optional[Sequence[Any]]
) -> List[str]:
    if gpu_ids is not None:
        resolved = [str(g).strip() for g in gpu_ids if str(g).strip() != ""]
        if not resolved:
            raise ValueError("gpu_ids resolved to an empty list")
        return resolved
    discovered = discover_gpu_ids()
    if num_gpus is not None:
        if num_gpus <= 0:
            raise ValueError(f"num_gpus must be positive, got {num_gpus}")
        return discovered[:num_gpus]
    return discovered


# ── GPU utilisation sampling ────────────────────────────────────────────


class _GpuSampler:
    """Best-effort, stdlib-only GPU utilisation sampler backed by ``nvidia-smi``.

    A sweep can look "done" while every GPU sat mostly idle (tiny batches, a
    load-per-cell anti-pattern, CPU-bound preprocessing). This sampler polls
    ``nvidia-smi`` during the run and accumulates per-GPU utilisation / memory
    so the pool can *report* whether the hardware was actually kept busy.

    It is entirely optional and fails silent: any error disables it and never
    affects scheduling. It only tracks the GPU ids the pool scheduled on, so a
    shared box (other users' GPUs) is not misattributed. Utilisation is a
    coarse occupancy signal (``nvidia-smi`` ``utilization.gpu`` = fraction of
    time a kernel was active over the sampling window), not FLOP efficiency —
    treat sustained low values as a *smell* to investigate, not a hard verdict.
    """

    _LOW_UTIL_PCT = 30.0

    def __init__(
        self,
        gpu_ids: Sequence[Any],
        *,
        enabled: Optional[bool] = None,
        min_interval: float = 5.0,
    ) -> None:
        self.gpu_ids = [str(g).strip() for g in gpu_ids if str(g).strip() != ""]
        self.min_interval = max(0.0, float(min_interval))
        self._last: Optional[float] = None
        self._acc: Dict[str, Dict[str, float]] = {
            g: {
                "samples": 0.0,
                "util_sum": 0.0,
                "util_peak": 0.0,
                "mem_used_sum": 0.0,
                "mem_used_peak": 0.0,
                "mem_total": 0.0,
            }
            for g in self.gpu_ids
        }
        if enabled is None:
            enabled = bool(self.gpu_ids) and self._nvidia_smi_available()
        self.enabled = bool(enabled) and bool(self.gpu_ids)

    @staticmethod
    def _nvidia_smi_available() -> bool:
        try:
            out = subprocess.run(
                ["nvidia-smi", "--version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            return out.returncode == 0
        except Exception:
            return False

    def maybe_sample(self, now: float) -> None:
        """Take a sample if at least ``min_interval`` seconds have elapsed."""
        if not self.enabled:
            return
        if self._last is not None and (now - self._last) < self.min_interval:
            return
        self._last = now
        self._sample_once()

    def _sample_once(self) -> None:
        try:
            out = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=index,utilization.gpu,memory.used,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            return
        if out.returncode != 0:
            return
        for line in out.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 4:
                continue
            idx = parts[0]
            acc = self._acc.get(idx)
            if acc is None:
                continue  # a GPU this pool did not schedule on — ignore
            try:
                util = float(parts[1])
                mem_used = float(parts[2])
                mem_total = float(parts[3])
            except ValueError:
                continue
            acc["samples"] += 1
            acc["util_sum"] += util
            acc["util_peak"] = max(acc["util_peak"], util)
            acc["mem_used_sum"] += mem_used
            acc["mem_used_peak"] = max(acc["mem_used_peak"], mem_used)
            acc["mem_total"] = mem_total

    def summary(self) -> Optional[Dict[str, Any]]:
        """Return an aggregate utilisation report, or ``None`` if not sampled."""
        if not self.enabled:
            return None
        per_gpu: Dict[str, Dict[str, Any]] = {}
        util_means: List[float] = []
        total_samples = 0
        for gpu, acc in self._acc.items():
            n = int(acc["samples"])
            if n == 0:
                continue
            total_samples += n
            mean_util = acc["util_sum"] / n
            util_means.append(mean_util)
            per_gpu[gpu] = {
                "samples": n,
                "util_mean_pct": round(mean_util, 1),
                "util_peak_pct": round(acc["util_peak"], 1),
                "mem_used_mean_mib": round(acc["mem_used_sum"] / n, 1),
                "mem_used_peak_mib": round(acc["mem_used_peak"], 1),
                "mem_total_mib": round(acc["mem_total"], 1),
            }
        if not per_gpu:
            return None
        overall_mean = sum(util_means) / len(util_means)
        return {
            "sampled": True,
            "sample_count": total_samples,
            "gpu_count": len(per_gpu),
            "util_mean_pct": round(overall_mean, 1),
            "util_peak_pct": round(max(g["util_peak_pct"] for g in per_gpu.values()), 1),
            "low_utilization": overall_mean < self._LOW_UTIL_PCT,
            "low_utilization_threshold_pct": self._LOW_UTIL_PCT,
            "per_gpu": per_gpu,
        }


# ── Job normalisation ──────────────────────────────────────────────────


def _normalise_jobs(jobs: Sequence[Job]) -> List[Dict[str, Any]]:
    normalised: List[Dict[str, Any]] = []
    for idx, job in enumerate(jobs):
        if isinstance(job, Mapping):
            argv = job.get("argv")
            if not argv:
                raise ValueError(f"job {idx} is missing a non-empty 'argv'")
            entry = {
                "name": str(job.get("name") or f"job{idx}"),
                "argv": [str(tok) for tok in argv],
                "extra_env": dict(job.get("extra_env") or {}),
                "cwd": job.get("cwd"),
            }
        elif isinstance(job, (list, tuple)):
            if not job:
                raise ValueError(f"job {idx} is an empty argv")
            entry = {
                "name": f"job{idx}",
                "argv": [str(tok) for tok in job],
                "extra_env": {},
                "cwd": None,
            }
        else:
            raise TypeError(
                f"job {idx} must be an argv list or a dict with 'argv', "
                f"got {type(job).__name__}"
            )
        normalised.append(entry)
    return normalised


# ── Progress reporting ─────────────────────────────────────────────────


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".progress-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


# ── Process control ────────────────────────────────────────────────────


def _launch(
    entry: Dict[str, Any],
    gpu: str,
    base_env: Mapping[str, str],
    log_dir: Optional[Path],
) -> _Active:
    env = dict(base_env)
    env["CUDA_VISIBLE_DEVICES"] = str(gpu)
    env.update({str(k): str(v) for k, v in entry["extra_env"].items()})

    log_handle = None
    log_path = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = str(log_dir / f"{entry['name']}.log")
        log_handle = open(log_path, "w", encoding="utf-8")

    popen_kwargs: Dict[str, Any] = {
        "env": env,
        "cwd": entry["cwd"],
        "stdout": log_handle,
        "stderr": subprocess.STDOUT if log_handle is not None else None,
    }
    # Start a new session/process group so a timed-out job's whole tree can be
    # killed, not just the immediate child.
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(entry["argv"], **popen_kwargs)
    except Exception:
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass
        raise
    return _Active(
        proc=proc,
        gpu=str(gpu),
        name=entry["name"],
        argv=entry["argv"],
        start=time.monotonic(),
        log_handle=log_handle,
        log_path=log_path,
    )


def _terminate(active: _Active, grace: float = 10.0) -> None:
    proc = active.proc
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
    except (ProcessLookupError, OSError):
        return
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, OSError):
        pass


# ── Public entry point ─────────────────────────────────────────────────


def gpu_pool_map(
    jobs: Sequence[Job],
    *,
    num_gpus: Optional[int] = None,
    gpu_ids: Optional[Sequence[Any]] = None,
    per_job_timeout: Optional[float] = None,
    progress_path: Optional[Union[str, os.PathLike]] = None,
    results_path: Optional[Union[str, os.PathLike]] = None,
    log_dir: Optional[Union[str, os.PathLike]] = None,
    poll_interval: float = 2.0,
    label: str = "jobs",
    env: Optional[Mapping[str, str]] = None,
    on_finish: Optional[Callable[[JobResult], None]] = None,
    sample_gpu: Optional[bool] = None,
    gpu_sample_interval: float = 5.0,
) -> List[JobResult]:
    """Run ``jobs`` across the visible GPUs with dynamic work-stealing.

    At most ``G`` jobs run concurrently (``G`` = number of resolved GPUs). Each
    child is bound to a distinct GPU via ``CUDA_VISIBLE_DEVICES`` and, as soon
    as any single child exits, the freed GPU is immediately reused for the next
    pending job — so a fast job never leaves its GPU idle waiting for a slow
    sibling.

    Args:
        jobs: sequence of argv lists or ``{"name","argv","extra_env","cwd"}``
            dicts. Each job is a child process.
        num_gpus: cap on GPUs to use (from the front of the discovered list).
            ``None`` uses all discovered GPUs. Ignored when ``gpu_ids`` is set.
        gpu_ids: explicit GPU ids to schedule on. Overrides ``num_gpus`` and
            discovery.
        per_job_timeout: kill a child (and its process group) after this many
            seconds; the result is marked ``timed_out``. ``None`` = no cap.
        progress_path: if set, an atomic ``progress.json`` is refreshed every
            poll with ``done/total/active/failed/running`` fields.
        results_path: if set, one JSON line per finished job is appended.
        log_dir: if set, each child's stdout+stderr go to
            ``<log_dir>/<name>.log``.
        poll_interval: seconds between status polls.
        label: human label used in ``progress.json``.
        env: base environment for children (defaults to ``os.environ``).
        on_finish: optional callback invoked with each :class:`JobResult` as it
            completes.
        sample_gpu: sample GPU utilisation via ``nvidia-smi`` while the sweep
            runs and publish an aggregate ``gpu`` report into ``progress.json``
            (per-GPU mean/peak utilisation + memory, and a ``low_utilization``
            flag). ``None`` (default) auto-enables it when ``nvidia-smi`` is
            present; pass ``False`` to disable. Sampling is best-effort and can
            never affect scheduling.
        gpu_sample_interval: minimum seconds between GPU samples (default 5).

    Returns:
        A list of :class:`JobResult` in completion order. The aggregate GPU
        utilisation report (when sampled) is published to ``progress.json``
        under the ``gpu`` key, not returned here, so the list contract is
        stable for existing callers.
    """
    entries = _normalise_jobs(jobs)
    total = len(entries)
    results: List[JobResult] = []
    if total == 0:
        if progress_path is not None:
            _write_progress(Path(progress_path), label, 0, 0, 0, 0, [], time.monotonic())
        return results

    resolved_gpus = _resolve_gpu_ids(num_gpus, gpu_ids)
    base_env = dict(env if env is not None else os.environ)
    progress = Path(progress_path) if progress_path is not None else None
    sampler = _GpuSampler(
        resolved_gpus,
        enabled=False if progress is None else sample_gpu,
        min_interval=gpu_sample_interval,
    )
    results_file = Path(results_path) if results_path is not None else None
    logs = Path(log_dir) if log_dir is not None else None
    if results_file is not None:
        results_file.parent.mkdir(parents=True, exist_ok=True)

    pending = list(entries)
    free_gpus: List[str] = list(resolved_gpus)
    active: List[_Active] = []
    failed = 0
    started = time.monotonic()

    def emit(result: JobResult) -> None:
        nonlocal failed
        if not result.ok:
            failed += 1
        results.append(result)
        if results_file is not None:
            with open(results_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(result.to_dict(), sort_keys=True) + "\n")
        if on_finish is not None:
            try:
                on_finish(result)
            except Exception:
                pass

    def record(active_job: _Active, returncode: Optional[int], timed_out: bool) -> None:
        if active_job.log_handle is not None:
            try:
                active_job.log_handle.close()
            except OSError:
                pass
        emit(
            JobResult(
                name=active_job.name,
                argv=active_job.argv,
                gpu=active_job.gpu,
                returncode=returncode,
                elapsed_s=round(time.monotonic() - active_job.start, 3),
                timed_out=timed_out,
                log_path=active_job.log_path,
            )
        )

    def refresh_progress() -> None:
        if progress is None:
            return
        running = [a.name for a in active]
        _write_progress(
            progress, label, len(results), total, len(active), failed, running,
            started, sampler.summary(),
        )

    try:
        while pending or active:
            sampler.maybe_sample(time.monotonic())
            # Fill every free GPU with a pending job (work-stealing refill).
            while pending and free_gpus:
                entry = pending.pop(0)
                gpu = free_gpus.pop(0)
                try:
                    active.append(_launch(entry, gpu, base_env, logs))
                except Exception as exc:  # launch failure — record and free GPU
                    free_gpus.append(gpu)
                    emit(
                        JobResult(
                            name=entry["name"],
                            argv=entry["argv"],
                            gpu=str(gpu),
                            returncode=None,
                            elapsed_s=0.0,
                            error=f"launch failed: {exc}",
                        )
                    )
            refresh_progress()

            # Reap finished / timed-out children; free their GPUs immediately.
            still_active: List[_Active] = []
            now = time.monotonic()
            for job in active:
                rc = job.proc.poll()
                if rc is not None:
                    record(job, rc, timed_out=False)
                    free_gpus.append(job.gpu)
                elif per_job_timeout is not None and (now - job.start) > per_job_timeout:
                    _terminate(job)
                    rc = job.proc.poll()
                    record(job, rc, timed_out=True)
                    free_gpus.append(job.gpu)
                else:
                    still_active.append(job)
            active = still_active
            refresh_progress()

            if active and not (pending and free_gpus):
                time.sleep(poll_interval)
    finally:
        # Best-effort cleanup so a caller interrupt never leaves orphans.
        for job in active:
            _terminate(job)
            if job.log_handle is not None:
                try:
                    job.log_handle.close()
                except OSError:
                    pass
        refresh_progress()

    return results


def _write_progress(
    path: Path,
    label: str,
    done: int,
    total: int,
    active: int,
    failed: int,
    running: List[str],
    started: float,
    gpu: Optional[Dict[str, Any]] = None,
) -> None:
    payload: Dict[str, Any] = {
        "label": label,
        "done": done,
        "total": total,
        "active": active,
        "failed": failed,
        "running": running,
        "elapsed_s": round(time.monotonic() - started, 3),
        "updated_at": time.time(),
    }
    if gpu is not None:
        payload["gpu"] = gpu
    _atomic_write_json(path, payload)


# ── CLI ────────────────────────────────────────────────────────────────


def _load_matrix(path: str) -> List[Job]:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if isinstance(data, dict) and "jobs" in data:
        data = data["jobs"]
    if not isinstance(data, list):
        raise ValueError(
            "matrix file must be a JSON list of argv lists / job objects "
            "(or an object with a 'jobs' list)"
        )
    return data


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run an experiment matrix across GPUs with dynamic work-stealing."
    )
    parser.add_argument("--matrix", required=True, help="JSON list of argv lists / job objects.")
    parser.add_argument("--num-gpus", type=int, default=None, help="Cap on GPUs (default: all visible).")
    parser.add_argument("--gpu-ids", default=None, help="Comma-separated explicit GPU ids.")
    parser.add_argument("--timeout", type=float, default=None, help="Per-job timeout (seconds).")
    parser.add_argument("--progress", default="progress.json", help="Progress JSON path.")
    parser.add_argument("--results", default=None, help="Results JSONL path (append).")
    parser.add_argument("--log-dir", default=None, help="Per-job stdout/stderr log directory.")
    parser.add_argument("--poll-interval", type=float, default=2.0, help="Status poll interval (seconds).")
    parser.add_argument("--label", default="jobs", help="Progress label.")
    parser.add_argument(
        "--no-gpu-sample",
        action="store_true",
        help="Disable nvidia-smi GPU utilisation sampling (on by default when nvidia-smi is present).",
    )
    parser.add_argument(
        "--gpu-sample-interval",
        type=float,
        default=5.0,
        help="Minimum seconds between GPU utilisation samples (default 5).",
    )
    args = parser.parse_args(argv)

    gpu_ids = None
    if args.gpu_ids:
        gpu_ids = [tok.strip() for tok in args.gpu_ids.split(",") if tok.strip()]

    jobs = _load_matrix(args.matrix)
    results = gpu_pool_map(
        jobs,
        num_gpus=args.num_gpus,
        gpu_ids=gpu_ids,
        per_job_timeout=args.timeout,
        progress_path=args.progress,
        results_path=args.results,
        log_dir=args.log_dir,
        poll_interval=args.poll_interval,
        label=args.label,
        sample_gpu=(False if args.no_gpu_sample else None),
        gpu_sample_interval=args.gpu_sample_interval,
    )
    ok = sum(1 for r in results if r.ok)
    failed = len(results) - ok
    print(f"gpu_pool_map: {ok} ok, {failed} failed / {len(results)} jobs", file=sys.stderr)
    _print_gpu_summary(args.progress)
    return 1 if failed else 0


def _print_gpu_summary(progress_path: Optional[str]) -> None:
    """Echo the GPU utilisation report from ``progress.json`` to stderr, if any."""
    if not progress_path:
        return
    try:
        with open(progress_path, "r", encoding="utf-8") as handle:
            gpu = json.load(handle).get("gpu")
    except Exception:
        return
    if not isinstance(gpu, dict) or not gpu.get("sampled"):
        return
    mean = gpu.get("util_mean_pct")
    peak = gpu.get("util_peak_pct")
    n = gpu.get("gpu_count")
    print(
        f"gpu_pool_map: GPU utilisation over {n} device(s): "
        f"mean {mean}% / peak {peak}%",
        file=sys.stderr,
    )
    if gpu.get("low_utilization"):
        thr = gpu.get("low_utilization_threshold_pct", 30.0)
        print(
            f"gpu_pool_map: WARNING — mean GPU utilisation {mean}% is below "
            f"{thr}%; the GPUs were mostly idle. Check for a load-per-cell "
            "anti-pattern, batches that are too small, or CPU-bound work "
            "(load the model/data ONCE, then loop+batch on the GPU).",
            file=sys.stderr,
        )


if __name__ == "__main__":  # pragma: no cover — CLI entry
    raise SystemExit(main())
