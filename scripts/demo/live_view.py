"""Read-only research viewer. Standard library only; never imports a controller.

python scripts/demo/live_view.py --source <light-study-or-experiment> [--port 8765]
See docs/usage/live-research-viewer.md for the display contract and limitations.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import math
from pathlib import Path
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "examples/recommendation/artifacts/replay-src"
LIGHT = ROOT / "skills/research-method-optimization/scripts/ml-trainer-light/scripts"
MAX_RECORD = 32 * 1024 * 1024


def load_pure(name):
    spec = importlib.util.spec_from_file_location(name, LIGHT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


aggregate = load_pure("research_state").aggregate
nondominated = load_pure("pareto").nondominated


def now():
    return datetime.now(timezone.utc).isoformat()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(encoded(value))
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Records:
    """Cache small files; a partial write never replaces a complete cached value."""
    def __init__(self, root):
        self.root, self.cache = root, {}
        self.offset, self.rows, self.ledger_stat = 0, [], None

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Record path escapes the selected study")
        return path

    def json(self, path, expected=None):
        path = self.path(path)
        stat = path.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
        if stat.st_size > MAX_RECORD:
            raise ValueError(f"Small-record limit exceeded: {path.name}")
        if path not in self.cache or self.cache[path][0] != signature:
            raw = path.read_bytes()
            after = path.stat()
            if signature != (after.st_mtime_ns, after.st_size):
                raise ValueError(f"Record is being written: {path.name}")
            value = json.loads(raw)
            self.cache[path] = (signature, hashlib.sha256(raw).hexdigest(), value)
        _, actual, value = self.cache[path]
        if expected and actual != expected:
            raise ValueError(f"Registered result digest mismatch: {path.name}")
        return value

    def events(self):
        path = self.path("events.jsonl")
        if not path.exists():
            if self.rows:
                raise ValueError("Previously observed ledger is missing")
            return []
        st = path.stat()
        signature = (st.st_mtime_ns, st.st_size, st.st_ino)
        if signature == self.ledger_stat:
            return self.rows
        if st.st_size < self.offset:
            raise ValueError("Previously observed ledger was truncated")
        # Append is the normal case. Replacement/truncation requires rebuilding.
        offset = self.offset if self.ledger_stat and st.st_ino == self.ledger_stat[2] and st.st_size > self.ledger_stat[1] else 0
        with path.open("rb") as stream:
            stream.seek(offset)
            raw = stream.read()
        end = raw.rfind(b"\n") + 1
        additions = [json.loads(line) for line in raw[:end].splitlines() if line.strip()]
        rows = (self.rows if offset else []) + additions
        if any(row.get("index") != i for i, row in enumerate(rows, 1)):
            raise ValueError("Ledger indices are not contiguous")
        if self.rows and rows[:len(self.rows)] != self.rows:
            raise ValueError("Previously observed ledger records changed")
        self.rows, self.offset = rows, offset + end
        self.ledger_stat = signature
        return rows


def node(key, name, parent=None, **extra):
    return dict(id=key, label=key, name=name, parent=parent, explicitParent=bool(parent),
                hypothesis="", description="", issues=[], status="pending", role="proposed",
                birthBasis="Recorded proposal", parentEvidence="", relation="Selected method parent", independent=not parent,
                proposalTime=None, proposalIndex=None, **extra)


def layout(nodes):
    """Stable columns: appending children does not reposition earlier nodes."""
    by = {n["id"]: n for n in nodes}
    if len(by) != len(nodes):
        raise ValueError("Duplicate method identity")
    occupied = {}
    for n in nodes:
        chain, cursor = [], n
        while cursor:
            if cursor["id"] in chain:
                raise ValueError("Cycle in recorded method parents")
            chain.append(cursor["id"])
            cursor = by.get(cursor["parent"])
        if n["parent"] and n["parent"] not in by:
            n["issues"].append("Recorded parent is not available: " + n["parent"])
            n["parent"] = None
            n["explicitParent"] = False
        depth = len(chain) - 1
        parent = by.get(n["parent"], {})
        lane = round(parent.get("y", 0) / 80)
        used = occupied.setdefault(depth, set())
        offset = 0
        while lane in used:
            offset += 1
            lane = round(parent.get("y", 0) / 80) + (offset + 1) // 2 * (-1 if offset % 2 else 1)
        used.add(lane)
        n.update(x=depth * 240, y=lane * 80)


def read_light(reader):
    config = reader.json("study.json")
    nodes, events, by, runs, emitted, definitions = [], [], {}, {}, {}, {}
    phase = "Search"
    for row in reader.events():
        kind, stamp, index = row["kind"], row.get("time"), row["index"]
        event = dict(time=stamp, source=f"events.jsonl:{index}")
        if kind == "proposal":
            p = row["proposal"]
            n = node(p["candidate_id"], p.get("hypothesis", p["candidate_id"])[:100], p.get("parent_id"))
            n.update(hypothesis=p.get("hypothesis", ""), description=p.get("intervention", ""),
                     role=p.get("role", "proposed"), proposalTime=stamp, proposalIndex=index,
                     parentEvidence=event["source"])
            nodes.append(n)
            by[n["id"]] = n
            events.append(dict(event, id=n["id"], kind="proposal", status="pending"))
        elif kind in ("binding", "launch"):
            key = row["binding" if kind == "binding" else "plan"]["candidate_id"]
            events.append(dict(event, id=key, kind=kind, status="implemented" if kind == "binding" else "launched"))
        elif kind == "result":
            r = reader.json(row["path"], row["sha256"])
            key = r["candidate_id"]
            if key not in by:
                raise ValueError("Result has no recorded proposal")
            history = runs.setdefault(key, [])
            if any(old["run_id"] == r["run_id"] for old in history):
                continue
            history.append(r)
            summary = next(x for x in aggregate({"candidate_id": key}, history)
                           if x["comparison_key"] == r["comparison_key"] and x["scope"] == r["scope"])
            group = r["scope"] + ":" + r["comparison_key"]
            directions = summary["objectives"]
            definitions[group] = directions
            values = summary["vector"] if summary["valid"] else {}
            if any(not finite(v) for v in values.values()):
                raise ValueError("Non-finite measurement")
            identity = (key, group)
            signature = digest([summary["method_identity"], values])
            new_result = bool(values) and emitted.get(identity) != signature
            if new_result:
                emitted[identity] = signature
            state = "attempt_failed" if r["status"] == "fail" else "complete" if summary["valid"] else "partial"
            events.append(dict(event, id=key, kind="result" if new_result else "attempt",
                               status=state, values=values if new_result else {}, comparison=group,
                               runCount=len(history), run_id=r["run_id"], action=r.get("action", "run"),
                               revision=r.get("revision"), evidence=row["path"],
                               result_time=r.get("completed_at"), issues=summary["issues"]))
        elif kind == "analysis":
            for key in row["analysis"]["candidate_ids"]:
                events.append(dict(event, id=key, kind="analysis", analysis=row["analysis"].get("hypothesis_analysis", "")))
        elif kind in ("stop", "resume"):
            phase = "Search closed" if kind == "stop" else "Search resumed"
    return dict(title=config.get("goal", "Research progress"), nodes=nodes, events=events,
                definitions=definitions, phase=phase, sourceKind="light", timeBasis="Recorded ledger order")


def read_experiment(reader, previous):
    """Observe version changes; never invent completion dates or recover overwritten results."""
    contract = reader.json("experiment_contract.json")
    protocol = contract["protocol"]
    roles = {m["method_id"]: m.get("role") for m in protocol["registration"]["methods"]}
    directions = {m["metric_id"]: m["direction"] for m in protocol["registration"]["metrics"]}
    if any(v not in ("higher", "lower") for v in directions.values()):
        raise ValueError("Metric direction must be higher or lower")
    result = deepcopy(previous) if previous and previous.get("sourceKind") == "experiment" else dict(nodes=[], events=[], definitions={})
    by = {n["id"]: n for n in result["nodes"]}
    stamp = now()
    for path in sorted(reader.root.glob("methods/*/method_versions.json")):
        data = reader.json(path)
        mid = data["method_id"]
        for version in data["versions"]:
            key = mid + "/" + version["version_id"]
            source = path.relative_to(reader.root).as_posix()
            parent = mid + "/" + version["parent_version_id"] if version.get("parent_version_id") else None
            if key not in by:
                n = node(key, data.get("method_name", mid), parent)
                n.update(description=version.get("description", ""), parentEvidence=source,
                         role=roles.get(mid, "proposed"), birthBasis="First observed by viewer; proposal time unavailable")
                by[key] = n
                result["nodes"].append(n)
                result["events"].append(dict(id=key, kind="proposal", time=stamp, timeBasis="observed", source=source, status="pending"))
            by[key]["description"] = version.get("description", "")
            if by[key]["parent"] != parent:
                raise ValueError("Previously observed parent changed; inspect the source record")
            measurement = version.get("result")
            if not measurement:
                continue
            mode = measurement["evaluation_type"]
            group = mode + ":" + digest([protocol.get("datasets"), protocol["configuration"][mode], directions])[:20]
            values = {}
            for cell in measurement["performance"]:
                samples = cell["value"]
                if not samples or not all(finite(v) for v in samples):
                    raise ValueError("Invalid measurement samples")
                values[cell["dataset_id"] + "/" + cell["metric_id"]] = sum(samples) / len(samples)
            required = {d["dataset_id"] + "/" + m for d in protocol["datasets"] for m in d["evaluation"]}
            if set(values) != required or not measurement.get("git_commit"):
                raise ValueError("Version result is incomplete or missing its code commit")
            result["definitions"][group] = {k: directions[k.split("/", 1)[1]] for k in values}
            fingerprint = digest([measurement["git_commit"], values, group])
            if by[key].get("lastMeasurement") != fingerprint:
                by[key]["lastMeasurement"] = fingerprint
                result["events"].append(dict(id=key, kind="result", time=stamp, timeBasis="observed", source=source,
                                             status="complete", values=values, comparison=group,
                                             revision=measurement["git_commit"], analysis=measurement.get("conclusion", "")))
    result.update(title=contract.get("experiment_name", "Research progress"), sourceKind="experiment",
                  timeBasis="Viewer observation order; original proposal/completion times unavailable", phase="Observed versions")
    return result


def views(snapshot):
    if snapshot.get("sourceKind") == "archive":
        return [dict(id=s["meta"]["key"], label=s["meta"]["title"]) for s in snapshot["studies"]]
    return [dict(id=group + "|" + metric, label=f"{group.split(':')[0]} · {metric} · {group.split(':', 1)[1][:8]}")
            for group, metrics in snapshot["definitions"].items() for metric in metrics]


def project_view(snapshot, selected=""):
    options = views(snapshot)
    selected = selected if any(v["id"] == selected for v in options) else options[0]["id"] if options else ""
    if snapshot.get("sourceKind") == "archive":
        data = deepcopy(next(s for s in snapshot["studies"] if s["meta"]["key"] == selected))
        data["meta"]["live"] = True
        data["meta"]["phase"] = "Historical archive · observing file changes"
        return data, options, selected
    group, metric = selected.split("|", 1) if selected else ("", "")
    direction = snapshot["definitions"].get(group, {}).get(metric, "higher")
    nodes, events = deepcopy(snapshot["nodes"]), []
    for e in snapshot["events"]:
        row = {k: v for k, v in e.items() if k != "values"}
        if e["kind"] == "result":
            if e.get("comparison") == group and metric in e["values"]:
                row["score"] = e["values"][metric]
            else:
                row["kind"] = "observation"
        events.append(row)
    layout(nodes)
    by = {n["id"]: n for n in nodes}
    if any(e["id"] not in by for e in events):
        raise ValueError("Event refers to an unknown candidate")
    latest = {e["id"]: e["values"] for e in snapshot["events"] if e["kind"] == "result" and e.get("comparison") == group}
    schema = snapshot["definitions"].get(group, {})
    front = nondominated({key: tuple(value[m] * (1 if d == "higher" else -1) for m, d in schema.items())
                         for key, value in latest.items() if set(value) == set(schema)}) if schema else []
    roots = [n["id"] for n in nodes if n["role"] == "baseline" and not n["parent"]]
    baseline = roots[0] if roots else None
    baseline_score = next((e["score"] for e in events if e["kind"] == "result" and e["id"] == baseline), None)
    return dict(meta=dict(key="live", title=snapshot["title"], live=True, generic=True, metric=metric or "Awaiting metrics",
                          direction=direction, root=baseline, baselineScore=baseline_score, finalBest=nodes[0]["id"] if nodes else None,
                          bounds=[min((n["x"] for n in nodes), default=0), min((n["y"] for n in nodes), default=0),
                                  max((n["x"] for n in nodes), default=300), max((n["y"] for n in nodes), default=100)],
                          phase=snapshot["phase"], timeNote=snapshot["timeBasis"], frontier_ids=front,
                          comparison=group, sourceKind=snapshot.get("sourceKind", "waiting")), nodes=nodes, events=events, reuse=[]), options, selected


class Viewer:
    def __init__(self, source, output=None):
        self.source = Path(source).resolve()
        if self.source.is_file():
            self.kind, root = "archive", self.source.parent
        else:
            root = self.source
            self.kind = "light" if (root / "study.json").exists() else "experiment"
        self.output = Path(output).resolve() if output else Path(tempfile.gettempdir()) / "copanion-live-view" / digest(str(self.source))[:16]
        if self.output.is_relative_to(root) or self.output.is_relative_to(ROOT):
            raise ValueError("Viewer output must be outside the study and repository")
        self.reader, self.snapshot, self.error = Records(root), None, None
        self.revision, self.updated, self.checked = "", None, None
        self.last_signature = None
        self.projected = None
        cache = self.output / "snapshot.json"
        if cache.exists():
            saved = json.loads(cache.read_bytes())
            if saved.get("source_identity") == digest(str(self.source)):
                self.snapshot = saved

    def signature(self):
        paths = set(self.reader.cache)
        if self.kind == "archive":
            paths.add(self.source)
        elif self.kind == "light":
            paths.update(self.source / p for p in ("study.json", "events.jsonl"))
        else:
            paths.add(self.source / "experiment_contract.json")
            paths.update(self.source.glob("methods/*/method_versions.json"))
        return tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else (str(p), None, None)
                     for p in sorted(paths))

    def poll(self):
        self.checked = now()
        try:
            if not self.error and self.last_signature == self.signature():
                return self.snapshot
            if self.kind == "archive":
                value = self.reader.json(self.source)
                snapshot = dict(sourceKind="archive", studies=value["studies"])
            else:
                snapshot = read_light(self.reader) if self.kind == "light" else read_experiment(self.reader, self.snapshot)
                if self.kind == "light" and self.snapshot and len(snapshot["events"]) < len(self.snapshot.get("events", [])):
                    raise ValueError("Source no longer contains previously observed history")
                project_view(snapshot)  # Reject corrupt lineage before publishing.
            snapshot.update(schema_version=1, source_identity=digest(str(self.source)))
            revision = digest(snapshot)
            if revision != self.revision:
                atomic(self.output / "snapshot.json", snapshot)
                self.snapshot, self.revision, self.updated = snapshot, revision, now()
            self.error = None
            self.last_signature = self.signature()
        except (OSError, ValueError, KeyError, TypeError, StopIteration, IndexError):
            # Do not expose arbitrary source text, commands, credentials or paths.
            self.error = "Source update is incomplete or invalid; keeping the last complete view. Check the source records."
        return self.snapshot

    def payload(self, selected=""):
        key = (self.revision, selected)
        if self.projected and self.projected[0] == key:
            data, options, selected = self.projected[1]
        else:
            if self.snapshot:
                projection = project_view(self.snapshot, selected)
            else:
                projection = project_view(dict(title="Waiting for research records", nodes=[], events=[], definitions={}, phase="Waiting", timeBasis="No complete source snapshot yet"))
            self.projected = (key, projection)
            data, options, selected = projection
        return dict(data=data, views=options, selected=selected, revision=self.revision, updated_at=self.updated,
                    warning=self.error, source_kind=self.kind)


def page():
    template = (ASSETS / "template.html").read_text(encoding="utf-8-sig")
    empty, _, _ = project_view(dict(title="Research progress", nodes=[], events=[], definitions={}, phase="Waiting", timeBasis=""))
    substitutions = dict(__TITLE__="Live research exploration", __AGENT__="Research", __SCOPE__="Read-only progress viewer",
                         __SHORT_METRIC__="Selected metric", __DATASETS__="Registered measurements", __CUTOFF__="Live",
                         __REUSE_DISABLED__="disabled", __REUSE_COUNT__="0", __REPLAY_DATA__=encoded(empty).decode().replace("<", "\\u003c"),
                         __DIALOG__='<dialog id="about-dialog"><div class="dialog-head"><h2>Live research view</h2><button id="close-about">Close</button></div><p>Reads registered records only. Mint means ever best for the selected comparable metric, including ties. It is not Pareto membership. Launch records do not prove a process is still alive.</p><p>UCT recommendations are shown only when recorded; this viewer does not generate or infer historical selections. Full training artifacts are not revalidated.</p><p>Ordinary version tables use viewer observation times and preserve only changes observed while this viewer is running. Earlier overwritten results cannot be recovered.</p></dialog>')
    template = template.replace('<style>/*__STYLES__*/</style>', '<link rel="stylesheet" href="styles.css">')
    template = template.replace('<script>/*__APP__*/</script>', '<script src="app.js"></script>')
    for key, value in substitutions.items():
        template = template.replace(key, value)
    return template.encode()


def response(viewer, path, if_none_match=None):
    """The same allowlisted resources for standalone HTTP and the Copanion API."""
    url = urlsplit(path)
    tag = None
    if url.path == "/api/snapshot":
        payload = viewer.payload(parse_qs(url.query).get("view", [""])[0])
        tag = '"' + digest([payload["revision"], payload["selected"], payload["warning"], payload["updated_at"]]) + '"'
        if if_none_match == tag:
            return 304, b"", {"ETag": tag}
        content, kind = encoded(payload), "application/json; charset=utf-8"
    elif url.path == "/":
        content, kind = page(), "text/html; charset=utf-8"
    elif url.path in ("/app.js", "/styles.css"):
        content = (ASSETS / url.path[1:]).read_bytes()
        kind = ("text/javascript" if url.path.endswith(".js") else "text/css") + "; charset=utf-8"
    else:
        return 404, b"Not found", {"Content-Type": "text/plain"}
    headers = {"Content-Type": kind, "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
    if tag:
        headers["ETag"] = tag
    return 200, content, headers


def serve(viewer, port, interval):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, content, headers = response(viewer, self.path, self.headers.get("If-None-Match"))
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_):
            pass

    class Server(HTTPServer):
        def service_actions(self):
            if time.monotonic() - self.last_poll >= interval:
                viewer.poll()
                self.last_poll = time.monotonic()

    viewer.poll()
    server = Server(("127.0.0.1", port), Handler)
    server.last_poll = time.monotonic()
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", type=Path, help="Viewer cache outside the study/repository (default: OS temp)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--interval", type=float, default=3)
    parser.add_argument("--once", action="store_true", help="Export one snapshot without starting HTTP")
    args = parser.parse_args()
    if not args.source.exists() or args.interval < 0.2:
        parser.error("Source must exist and interval must be at least 0.2 seconds")
    viewer = Viewer(args.source, args.output)
    if args.once:
        viewer.poll()
        if viewer.error:
            parser.error(viewer.error)
        print(viewer.output / "snapshot.json")
        return
    with serve(viewer, args.port, args.interval) as server:
        print(f"Viewer: http://127.0.0.1:{server.server_port}/", flush=True)
        print(f"Display cache: {viewer.output}", flush=True)
        server.serve_forever(poll_interval=min(args.interval, 0.5))


if __name__ == "__main__":
    main()
