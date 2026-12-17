"""Check baseline version ancestry, evidence, and selected-result consistency."""
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path


def validate_baseline_versions(root, experiment, methods, selections):
    root, experiment = Path(root).resolve(), Path(experiment)
    errors = []

    def fail(label, message):
        errors.append(f"{label}: {message}")

    def path(value, label):
        if not isinstance(value, str) or not value.strip():
            fail(label, "expected a workspace-relative path")
            return None
        try:
            p = Path(value)
            resolved = (root / p).resolve()
            if p.is_absolute() or not resolved.is_relative_to(root) or not resolved.exists():
                raise ValueError("path must exist inside the workspace")
            return resolved
        except (ValueError, OSError, RuntimeError) as exc:
            fail(label, str(exc))
            return None

    def read(file):
        try:
            if not file.resolve().is_relative_to(root):
                raise ValueError("artifact outside workspace")
            data = json.loads(file.read_text())
            if not isinstance(data, dict) or "template" in data:
                raise ValueError("expected an object without a template marker")
            return data
        except (OSError, ValueError, RuntimeError) as exc:
            fail(file, f"cannot read registry: {exc}")
            return {}

    def records(data, key, label):
        value = data.get(key)
        if not isinstance(value, list) or any(not isinstance(r, dict) for r in value):
            fail(label, f"{key} must be a list of objects")
            return []
        return value

    def commit(value, label):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
            fail(label, "expected a full tested Git commit")

    selected_rows = {r.get("method_id"): r for r in selections if isinstance(r, dict)}
    for method in methods:
        if method.get("role") != "baseline":
            continue
        mid = method.get("method_id")
        if not isinstance(mid, str) or Path(mid).name != mid or mid in {".", ".."}:
            fail(experiment, "invalid baseline method_id")
            continue
        home = experiment / "baselines" / mid
        index = read(home / f"{mid}.json")
        for key in ("current_version_id", "selected_version_id", "versions"):
            if key not in index:
                fail(home, f"missing field {key}")
        if index.get("method_id") != mid or index.get("method_name") != method.get("method_name"):
            fail(home, "method ID/name must match methods.json")
        versions = {}
        chosen_runs = {}
        for version in records(index, "versions", home):
            for key in ("parent_version_id", "version_git_commit", "version_evaluation"):
                if key not in version:
                    fail(home, f"missing version field {key}")
            vid = version.get("version_id")
            if not isinstance(vid, str) or not vid.strip() or Path(vid).name != vid or vid in {".", ".."}:
                fail(home, "invalid version_id")
                continue
            if vid in versions:
                fail(home, f"duplicate version_id: {vid}")
            versions[vid] = version
            if not isinstance(version.get("version_description"), str) or not version["version_description"].strip():
                fail(home, f"{vid}: missing version description")
            directory = path(version.get("version_path"), home)
            if directory != (home / "versions" / vid).resolve():
                fail(home, f"{vid}: version_path must identify this baseline version")
                continue
            if not (directory / "method.md").is_file() or not (directory / "method.md").resolve().is_relative_to(root):
                fail(directory, "missing method.md")
            result = read(directory / "results.json")
            if "selected_run" not in result:
                fail(directory, "missing field selected_run")
            for key, expected in (("method_id", mid), ("version_id", vid),
                                  ("parent_version_id", version.get("parent_version_id")),
                                  ("version_git_commit", version.get("version_git_commit"))):
                if key not in result or result[key] != expected:
                    fail(directory, f"{key} disagrees with version index")
            runs = {}
            for run in records(result, "runs", directory):
                rid = run.get("run_id")
                if not isinstance(rid, str) or not rid.strip() or rid in runs:
                    fail(directory, "run IDs must be unique nonempty strings")
                    continue
                runs[rid] = run
                commit(version.get("version_git_commit"), directory)
                commit(run.get("evaluation_git_commit"), directory)
                if run.get("evaluation_type") not in ("iteration", "full"):
                    fail(directory, "evaluation_type must be iteration or full")
                try:
                    stamp = run["evaluation_time"]
                    timestamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if "T" not in stamp or timestamp.tzinfo is None or timestamp.utcoffset() != timezone.utc.utcoffset(timestamp):
                        raise ValueError("not UTC")
                except (KeyError, TypeError, AttributeError, ValueError):
                    fail(directory, "evaluation_time must be a UTC ISO 8601 timestamp")
                values = run.get("evaluation_result")
                if not isinstance(values, dict) or not values:
                    fail(directory, "evaluation_result must contain datasets")
                    continue
                for metrics in values.values():
                    if not isinstance(metrics, dict):
                        fail(directory, "expected metric object")
                        continue
                    evidence = metrics.get("evidence")
                    if not isinstance(evidence, list) or not evidence:
                        fail(directory, "missing repetition evidence")
                        evidence = []
                    for item in evidence:
                        path(item, directory)
                    if len(metrics) < 2:
                        fail(directory, "missing metrics")
                    for key, numbers in metrics.items():
                        if key == "evidence":
                            continue
                        if (not isinstance(numbers, list) or not numbers or len(numbers) != len(evidence)
                                or any(type(n) not in (int, float) or not math.isfinite(n) for n in numbers)):
                            fail(directory, "metrics must be finite arrays aligned with evidence")
            rid = result.get("selected_run")
            summary = version.get("version_evaluation")
            if rid is None:
                if summary is not None:
                    fail(directory, "summary must be null without a selected run")
            elif not isinstance(rid, str) or rid not in runs:
                fail(directory, "selected_run must reference a version-local run ID")
            else:
                chosen = runs[rid]
                chosen_runs[vid] = chosen
                values = chosen.get("evaluation_result", {})
                expected = {k: chosen.get(k) for k in ("run_id", "evaluation_type", "evaluation_time")}
                expected["evaluation_result"] = {
                    did: {k: v for k, v in metrics.items() if k != "evidence"}
                    for did, metrics in values.items() if isinstance(metrics, dict)
                } if isinstance(values, dict) else None
                if summary != expected:
                    fail(directory, "version summary must match selected run excluding evidence")
        for vid in versions:
            chain, cursor = set(), vid
            while cursor is not None:
                if not isinstance(cursor, str) or cursor not in versions or cursor in chain:
                    fail(home, f"{vid}: invalid parent reference or ancestry cycle")
                    break
                chain.add(cursor)
                cursor = versions[cursor].get("parent_version_id")
        current, selected = index.get("current_version_id"), index.get("selected_version_id")
        if not isinstance(current, str) or current not in versions:
            fail(home, "current_version_id must reference a version")
        if selected is not None and (not isinstance(selected, str) or selected not in versions):
            fail(home, "selected_version_id must reference a version")
            continue
        document_version = selected if method.get("status") == "completed" else current
        if isinstance(document_version, str) and document_version in versions:
            spec = home / "versions" / document_version / "method.md"
            if path(method.get("document_path"), home) != spec.resolve():
                fail(home, "document_path must identify the current specification (selected at completion)")
        row = selected_rows.get(mid, {})
        if selected is None:
            if method.get("status") == "completed" or row.get("selected_results") is not None:
                fail(home, "completed/selected baseline requires selected_version_id")
            continue
        run = chosen_runs.get(selected, {})
        if run.get("evaluation_type") != "full":
            fail(home, "selected baseline version requires a selected full run")
        expected = versions[selected].get("version_evaluation")
        expected = expected if isinstance(expected, dict) else {}
        info = row.get("run_info")
        info = info if isinstance(info, dict) else {}
        if row.get("selected_results") != expected.get("evaluation_result"):
            fail(home, "experiment metrics must match selected baseline version")
        if (info.get("method_git_commit") != versions[selected].get("version_git_commit")
                or info.get("evaluation_git_commit") != run.get("evaluation_git_commit")
                or info.get("evaluation_type") != "full"):
            fail(home, "experiment run commits/type must match selected baseline version")
        output = path(info.get("selected_run"), home)
        values = run.get("evaluation_result", {})
        if output and isinstance(values, dict):
            for metrics in values.values():
                for item in metrics.get("evidence", []) if isinstance(metrics, dict) else []:
                    evidence = path(item, home)
                    if evidence and not evidence.is_relative_to(output):
                        fail(home, "selected output must contain the selected run's evidence")
    return errors
