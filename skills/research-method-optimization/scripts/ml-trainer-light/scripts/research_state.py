"""Ledger persistence and verified measurement views; no research stage machine."""
from collections import defaultdict
from statistics import mean, stdev
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile


def now():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def locked(root):
    with (Path(root) / ".write.lock").open("a+b") as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def events(root):
    path = Path(root) / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def append(root, kind, payload):
    # Caller owns the short write lock. A corrupt/truncated ledger is reported,
    # not silently repaired by dropping historical experiments.
    index = len(events(root)) + 1
    row = {"index": index, "time": now(), "kind": kind, **payload}
    with (Path(root) / "events.jsonl").open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return row


def aggregate(proposal, runs):
    """One immutable method per candidate; first intact success per planned cell."""
    by_context = defaultdict(list)
    for run in runs:
        if run["candidate_id"] == proposal["candidate_id"]:
            by_context[(run["scope"], run["comparison_key"])].append(run)
    rows = []
    for (scope, comparison), attempts in by_context.items():
        contract = attempts[0]["comparison"]
        required = {(data, seed) for data in contract["datasets"] for seed in contract["seeds"]}
        chosen, issues = {}, []
        for run in attempts:
            if run.get("evidence_issue"):
                issues.append(run["evidence_issue"])
            elif run["status"] == "success":
                chosen.setdefault((run["dataset_id"], run["seed"]), run)
        identities = {run["method_identity"] for run in attempts}
        complete = set(chosen) == required and len(identities) == 1
        if len(identities) != 1:
            issues.append("mixed method versions cannot complete each other's coverage")
        missing = sorted(required - chosen.keys())
        if missing:
            issues.append(f"missing valid dataset/seed cells: {missing}")
        vector, summary = {}, {}
        objectives = {f"{data}/{metric}": direction for data in contract["datasets"]
                      for metric, direction in contract["objectives"].items()}
        if complete:
            for key in objectives:
                data, metric = key.split("/", 1)
                values = [next(m["reported_value"] for m in chosen[(data, seed)]["metrics"]
                               if m["metric_id"] == metric) for seed in contract["seeds"]]
                vector[key] = mean(values)
                summary[key] = {"n": len(values), "mean": mean(values),
                                "std": stdev(values) if len(values) > 1 else None,
                                "values": values}
        sample = next(iter(chosen.values()), attempts[-1])
        rows.append({**proposal, "scope": scope, "comparison_key": comparison,
                     "status": "success" if complete else "fail" if any(
                         run["status"] == "fail" for run in attempts) else "incomplete",
                     "valid": complete, "vector": vector, "sample_summary": summary,
                     "objectives": objectives, "method_identity": sample["method_identity"],
                     "execution_version": sample["method_identity"], "revision": sample["revision"],
                     "selection_eligible": scope == "search", "issues": sorted(set(issues)),
                     "evidence": [r["result_path"] for r in chosen.values()]})
    return rows or [proposal]


def project(history, runs):
    """Derive measurements/history from already verified runs; never rehash files."""
    bound = {r["binding"]["candidate_id"] for r in history if r["kind"] == "binding"}
    proposals = [{**r["proposal"], "selected": r["proposal"]["candidate_id"] in bound}
                 for r in history if r["kind"] == "proposal"]
    by_path = {r["result_path"]: r for r in runs}
    settlements = deepcopy([r["settlement"] for r in history if r["kind"] == "settlement"])
    for settlement in settlements:
        for candidate in settlement["candidates"]:
            problems = [p for p in candidate.get("evidence", [])
                        if p not in by_path or by_path[p].get("evidence_issue")]
            if problems:
                candidate.update(valid=False, status="incomplete", vector={},
                                 issues=[f"settled evidence no longer intact: {problems}"])
    return {"active_attempt_id": "study", "proposals": proposals, "runs": runs,
            "candidates": [r for p in proposals for r in aggregate(p, runs)],
            "settlements": settlements,
            "analyses": [r["analysis"] for r in history if r["kind"] == "analysis"]}


def active_stop(history):
    return next((r if r["kind"] == "stop" else None for r in reversed(history)
                 if r["kind"] in ("stop", "resume")), None)
