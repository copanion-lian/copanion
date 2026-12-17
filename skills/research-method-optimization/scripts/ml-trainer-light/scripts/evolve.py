"""ml-trainer-light: an evidence adapter for an agent's five-stage research loop.

No LLM controller, stage scheduler, promotion engine, or second memory database.
Python 3.10+, Git; the selected training/scoring programs own their dependencies.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

import evidence as ev
from evidence import file_signature, share_verified_copy
from research_state import append, events, locked, now, read, write, project, active_stop
from memory import build_memory
from pareto import search_view
from context_view import compact_context, compact_json


def require(condition, explanation):
    if not condition:
        raise ev.EvidenceError(explanation)


class Study:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.config = read(self.root / "study.json")

    @classmethod
    def init(cls, root, config):
        root = Path(root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        require(config.get("goal") and config.get("task_contract"), "goal and task_contract are required")
        require(config.get("datasets") and config.get("seeds"), "datasets and seeds are required")
        require(all(isinstance(s, int) and not isinstance(s, bool) for s in config["seeds"])
                and len(set(config["seeds"])) == len(config["seeds"]), "seeds must be unique integers")
        objectives = config.get("objectives", {})
        require(objectives and all(v in ("higher", "lower") for v in objectives.values()), "invalid objectives")
        require(all("/" not in key for key in [*objectives, *config["datasets"]]), "IDs cannot contain /")
        scoring = config.get("scoring", {})
        require(scoring.get("files") and scoring.get("command") and scoring.get("semantics"), "scoring dependencies, command and semantics required")
        require(set(objectives) <= scoring["semantics"].keys(), "all objectives need metric semantics")
        require(set(scoring.get("core_files", scoring["files"])) <= set(scoring["files"]), "core_files must be captured scoring files")
        require(scoring.get("core_files", scoring["files"]), "core scoring dependencies cannot be empty")
        pool_size = config.get("parent_pool_size", 8)
        require(pool_size is None or (type(pool_size) is int and pool_size > 0),
                "parent_pool_size must be a positive integer or null")
        with locked(root):
            require(not (root / "study.json").exists(), "study already exists; never reset its budget/history")
            write(root / "study.json", {**config, "created_at": now(), "format": 1})
        return cls(root)

    def history(self, kind=None):
        rows = events(self.root)
        return [row for row in rows if row["kind"] == kind] if kind else rows

    def active_stop(self):
        """A user continuation supersedes a stop, without erasing its history."""
        return active_stop(self.history())

    def continuation(self):
        rows = self.history("resume")
        return rows[-1] if rows else None

    def resume(self, instruction_path, quote, goal):
        """Record explicit user authority; preserve protocols, budget and evidence."""
        require(quote.strip() and goal.strip(), "literal user instruction and goal required")
        path = ev._file(self.root, instruction_path)
        require(quote in path.read_text(encoding="utf-8-sig"), "resume quote absent from source")
        proof = ev.bind_artifacts(self.root, {"source": str(path)})
        with locked(self.root):
            stop = self.active_stop()
            require(stop, "Search is already open")
            records = self._records()
            pending = {r["plan"]["run_id"] for r in self.history("launch")} - {r["run_id"] for r in records}
            require(not pending, f"resolve unfinished launches before resuming: {sorted(pending)}")
            decision = {"source": "user", "instruction": proof, "quote": quote, "goal": goal,
                        "supersedes_request_id": stop["request_id"],
                        "prior_full_exposed": any(r.get("scope") == "full" for r in records)}
            append(self.root, "resume", decision)
        return self.continuation()

    def proposal(self, candidate_id):
        found = [r["proposal"] for r in self.history("proposal") if r["proposal"]["candidate_id"] == candidate_id]
        require(len(found) == 1, f"unknown or ambiguous candidate: {candidate_id}")
        return found[0]

    @ev.verification_batch()
    def propose(self, proposal):
        # Scientific intent is input; execution identity and validity are tool-owned.
        p = {k: deepcopy(v) for k, v in proposal.items() if k in (
            "candidate_id", "parent_id", "parent_comparison_key", "role",
            "hypothesis", "mechanism", "intervention", "falsifier", "questions", "parent_eligible")}
        p.setdefault("candidate_id", "c-" + uuid.uuid4().hex[:12])
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", p.get("candidate_id", "")), "invalid candidate_id")
        require(all(p.get(k) for k in ("hypothesis", "mechanism", "intervention", "falsifier")), "describe hypothesis, mechanism, intervention and falsifier")
        p.update(attempt_id="study", scope="search", selection_eligible=True)
        p.setdefault("parent_id", None)
        p.setdefault("role", "proposed")
        p["selected"] = False
        require(p["role"] in ("baseline", "control", "proposed"), "invalid candidate role")
        p.setdefault("parent_eligible", True)
        if p["parent_id"]:
            facts = self.facts()
            parent = self._candidate(facts, p["parent_id"], comparison_key=p.get("parent_comparison_key"))
            population = search_view(facts, seed=0, count=1)
            require(any(parent["candidate_id"] in group["eligible_parent_ids"] and group["comparison_key"] == parent["comparison_key"]
                        for group in population["groups"]), "parent needs comparable measured evidence and valid restorable lineage")
            p["parent_revision"] = parent["revision"]
            p["parent_method_identity"] = parent["method_identity"]
        with locked(self.root):
            require(not self.active_stop(), "Search has stopped")
            require(not any(r["proposal"]["candidate_id"] == p["candidate_id"] for r in self.history("proposal")), "candidate already exists")
            append(self.root, "proposal", {"proposal": p})
        return p

    def bind(self, candidate_id, implementation):
        """Fill implementation after design; drafts can be replaced before execution."""
        p = self.proposal(candidate_id)
        b = deepcopy(implementation)
        require(all(b.get(k) for k in ("code_root", "implementation_files", "command")), "code_root, implementation_files and command required")
        b["code_root"] = str(Path(b["code_root"]).resolve())
        require(isinstance(b["command"], list) and all(isinstance(s, str) for s in b["command"]), "command must be an argv array")
        require(any("{output}" in part for part in b["command"]), "training command must write {output}")
        b.setdefault("configuration_files", [])
        b.setdefault("config", {})
        b["candidate_id"] = p["candidate_id"]
        with locked(self.root):
            require(not self.active_stop(), "Search has stopped")
            require(not any(r["plan"]["candidate_id"] == candidate_id for r in self.history("launch")), "executed candidate bindings are immutable; create a new candidate for a changed method")
            append(self.root, "binding", {"binding": b})
        return b

    def binding(self, candidate_id):
        rows = [r["binding"] for r in self.history("binding") if r["binding"]["candidate_id"] == candidate_id]
        require(rows, f"implement and bind {candidate_id} before preparing execution")
        return rows[-1]

    @ev.verification_batch()
    def protocol(self, scope):
        c = self.config
        datasets = {}
        for key, data in c["datasets"].items():
            require(scope in data, f"dataset {key} has no {scope} split")
            split = data[scope]
            require(split.get("description") and split.get("files"), "split semantics and actual data files required")
            datasets[key] = {"description": split["description"], "files": {
                role: ev.file_digest(ev._file(self.root, path)) for role, path in split["files"].items()}}
        s = c["scoring"]
        return {"task_contract": c["task_contract"], "scope": scope, "datasets": datasets,
                "seeds": c.get("full_seeds", c["seeds"]) if scope == "full" else c["seeds"],
                "objectives": c["objectives"], "semantics": {k: s["semantics"][k] for k in c["objectives"]},
                "scorer": ev.capture_scoring(self.root, evaluator_files=s.get("core_files", s["files"]),
                                             metric_semantics=s["semantics"])["identity"]["evaluator"],
                "scoring_command": s["command"]}

    @ev.verification_batch()
    def capture(self, p, b, dataset_id, seed, scope):
        data = self.config["datasets"][dataset_id][scope]
        s = self.config["scoring"]
        return ev.capture_execution(self.root, code_root=b["code_root"],
            implementation_files=b["implementation_files"], configuration_files=b["configuration_files"],
            mechanism=p["mechanism"], config=b["config"],
            entrypoint={"command": b["command"], "dataset": dataset_id, "seed": seed, "scope": scope,
                        "inputs": {role: ev.file_digest(ev._file(self.root, path)) for role, path in data["files"].items()}},
            dataset={"id": dataset_id, "scope": scope, "description": data["description"]},
            manifests=data["files"], evaluator_files=s["files"],
            metric_semantics={"definitions": s["semantics"], "command": s["command"]},
            seeds=[seed], task_contract=self.config["task_contract"])

    @ev.verification_batch()
    @ev.verification_batch()
    def prepare(self, candidate_id, dataset_id=None, seed=None, scope="search"):
        require(scope in ("search", "full"), "scope must be search or full")
        p, b = self.proposal(candidate_id), self.binding(candidate_id)
        protocol = self.protocol(scope)
        dataset_id = dataset_id or (next(iter(protocol["datasets"])) if len(protocol["datasets"]) == 1 else None)
        seed = protocol["seeds"][0] if seed is None and len(protocol["seeds"]) == 1 else seed
        require(dataset_id in protocol["datasets"] and seed in protocol["seeds"], "unplanned dataset/seed cell")
        captured = self.capture(p, b, dataset_id, seed, scope)
        method = ev.digest({**{k: captured["identity"][k] for k in ("implementation", "mechanism", "config")},
                            "command": captured["identity"]["entrypoint"]["command"]})
        if scope == "full":
            stop = self.active_stop()
            require(stop, "Full follows Search-stop review and exact version selection")
            selected = stop["selected"]
            require(any(row["candidate_id"] == candidate_id and row["method_identity"] == method for row in selected), "Full code/config must match a selected real Search version")
        else:
            require(not self.active_stop(), "Search is closed; do not inspect Full to tune Search")
        previous = [r["plan"] for r in self.history("launch") if r["plan"]["candidate_id"] == candidate_id]
        require(all(row["method_identity"] == method for row in previous), "candidate method changed after execution; record the changed method as a new candidate")
        parent_commit = p.get("parent_revision", {}).get("commit")
        revision = ev.snapshot_revision(b["code_root"], b["implementation_files"], parent_commit=parent_commit)
        revision["code_path"] = "."
        ev.verify_revision_files(b["code_root"], revision, [captured])
        rid = uuid.uuid4().hex[:16]
        plan = {"run_id": rid, "run_name": rid, "candidate_id": candidate_id, "parent_id": p["parent_id"],
                "attempt_id": "study", "dataset_id": dataset_id, "seed": seed, "scope": scope,
                "comparison": protocol, "comparison_key": ev.digest(protocol),
                "method_identity": method, "execution_version": method, "revision": revision,
                "binding": b, "capture": captured, "role": p["role"], "created_at": now()}
        plan["scoring_bundle"] = ev.preserve_scoring(self.root, captured)
        write(self.root / f"runs/{rid}/plan.json", plan)
        return plan

    def _expand(self, command, plan, run_dir):
        data = self.config["datasets"][plan["dataset_id"]][plan["scope"]]["files"]
        bundle = self.root / "runs/scorers" / ev.digest(plan["capture"]["identity"]["evaluator"])[:20]
        values = {"python": sys.executable, "code": plan["binding"]["code_root"],
                  "workspace": str(self.root), "scoring": str(bundle), "seed": str(plan["seed"]),
                  "dataset": plan["dataset_id"], "scope": plan["scope"],
                  "output": str(run_dir / "output.json"), "metrics": str(run_dir / "metrics.json")}
        values.update({"data:" + k: str(ev._file(self.root, v)) for k, v in data.items()})
        result = []
        for part in command:
            for key, value in values.items():
                part = part.replace("{" + key + "}", value)
            require(not re.search(r"\{(?:python|code|workspace|scoring|seed|dataset|scope|output|metrics|data:)[^}]*\}", part), "unresolved command placeholder")
            result.append(part)
        return result

    def run(self, run_id, timeout=None):
        path = self.root / "runs" / run_id
        plan = read(path / "plan.json")
        p, b = self.proposal(plan["candidate_id"]), plan["binding"]
        with ev.verification_batch():
            require(self.protocol(plan["scope"]) == plan["comparison"], "prepared protocol changed")
            require(not ev.verify_execution(plan["capture"], self.capture(p, b, plan["dataset_id"], plan["seed"], plan["scope"])), "prepared execution changed; prepare again")
            if p.get("parent_revision"):
                ev.verify_parent_checkout(b["code_root"], p["parent_revision"]["commit"])
            ev.verify_revision_files(b["code_root"], plan["revision"], [plan["capture"]])
            with locked(self.root):
                require(not (path / "result.json").exists() and not any(r["plan"]["run_id"] == run_id for r in self.history("launch")), "run already launched; retry with a new prepared run")
                stop = self.active_stop()
                if plan["scope"] == "full":
                    require(stop and any(r["candidate_id"] == plan["candidate_id"] and r["method_identity"] == plan["method_identity"]
                                         for r in stop["selected"]), "Full requires a current selected Search-stop version")
                else:
                    require(not stop, "Search stopped after this run was prepared")
                prior = [r["plan"] for r in self.history("launch") if r["plan"]["candidate_id"] == plan["candidate_id"]]
                require(all(r["method_identity"] == plan["method_identity"] for r in prior), "another launch fixed a different candidate version")
                append(self.root, "launch", {"plan": {key: plan[key] for key in ("run_id", "candidate_id", "method_identity")}})
            result = {k: plan[k] for k in ("run_id", "run_name", "candidate_id", "parent_id", "attempt_id", "dataset_id", "seed", "scope", "comparison", "comparison_key", "method_identity", "execution_version", "revision")}
            result.update(result_path=f"runs/{run_id}/result.json", source=f"runs/{run_id}/result.json", started_at=now())
            action, source = "run", None
            for old in reversed(self._records()):
                if old["candidate_id"] != plan["candidate_id"] or old["scope"] != plan["scope"]:
                    continue
                previous = old.get("execution", {})
                if old["status"] != "success" or previous.get("verified") is not True:
                    continue
                expected, actual = plan["capture"]["identity"], previous.get("identity", {})
                # Incompatible cells cannot be reused. Inspect their small registered
                # records, but do not hash unrelated multi-GB prediction archives.
                if any(expected.get(key) != actual.get(key)
                       for key in (expected.keys() | actual.keys()) - ev.SCORING_FIELDS):
                    continue
                decision = ev.reuse_decision(plan["capture"], old, source_workspace=self.root)
                if decision["action"] != "run":
                    action, source = decision["action"], old
                    break
            result.update(action=action, reused_from=source["run_id"] if source else None)
        try:
            if source:
                source_output = ev._file(self.root, source["execution"]["artifacts"]["output"]["path"])
                source_signature = file_signature(source_output)
                shutil.copyfile(source_output, path / "output.json")
                (path / "train.log").write_text(f"{action} from {source['result_path']}\n", encoding="utf-8")
            else:
                self._command(self._expand(b["command"], plan, path), b["code_root"], path / "train.log", timeout)
            if action == "reuse_scores":
                write(path / "metrics.json", {m["metric_id"]: m["reported_value"] for m in source["metrics"]})
                (path / "score.log").write_text(f"Verified score reuse from {source['result_path']}\n", encoding="utf-8")
            else:
                bundle = self.root / "runs/scorers" / ev.digest(plan["capture"]["identity"]["evaluator"])[:20]
                self._command(self._expand(self.config["scoring"]["command"], plan, path), bundle, path / "score.log", timeout,
                              env=dict(os.environ, PYTHONPATH=str(bundle), PYTHONDONTWRITEBYTECODE="1"))
            raw = read(path / "metrics.json")
            require(isinstance(raw, dict) and set(self.config["objectives"]) <= raw.keys(), "scorer omitted an objective")
            require(all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in raw.values()), "scorer returned non-finite/non-numeric metrics")
            metrics = [{"metric_id": key, "reported_value": value} for key, value in sorted(raw.items())]
            with ev.verification_batch():
                after = self.capture(p, b, plan["dataset_id"], plan["seed"], plan["scope"])
                require(self.protocol(plan["scope"]) == plan["comparison"], "comparison protocol changed during execution")
                artifacts = {"output": f"runs/{run_id}/output.json", "metrics": f"runs/{run_id}/metrics.json",
                             "log": f"runs/{run_id}/train.log", "score_log": f"runs/{run_id}/score.log"}
                artifacts.update({"scorer:" + key: value for key, value in plan["scoring_bundle"]["files"].items()})
                output_signature = file_signature(path / "output.json")
                execution = ev.complete_execution(plan["capture"], after, workspace=self.root, artifacts=artifacts, metrics=metrics)
            if source:
                same_bytes = execution["artifacts"]["output"]["sha256"] == source["execution"]["artifacts"]["output"]["sha256"]
                shared = same_bytes and share_verified_copy(source_output, path / "output.json", source_signature, output_signature)
                result["output_storage"] = {"mode": "shared_immutable" if shared else "independent_copy", "source_run_id": source["run_id"]}
            result.update(status="success", metrics=metrics, execution=execution)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result.update(status="fail", error=f"{type(exc).__name__}: {exc}", metrics=[], execution={**plan["capture"], "verified": False})
        result["completed_at"] = now()
        with locked(self.root):
            write(path / "result.json", result)
            append(self.root, "result", {"path": result["result_path"], "sha256": ev.file_digest(path / "result.json")})
        return result

    @staticmethod
    def _command(command, cwd, log, timeout, env=None):
        with log.open("w", encoding="utf-8") as stream:
            stream.write(json.dumps(command, ensure_ascii=False) + "\n")
            stream.flush()
            # subprocess timeout targets only this child. No console-wide signal
            # or PID liveness probe, including on Windows.
            completed = subprocess.run(command, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout, env=env)
        require(completed.returncode == 0, f"command exited {completed.returncode}; inspect {log}")

    def _records(self, history=None):
        """Read intact ledger records; this does not verify their large artifacts."""
        runs = []
        for row in (self.history() if history is None else history):
            if row["kind"] != "result":
                continue
            path = ev._file(self.root, row["path"])
            require(ev.file_digest(path) == row["sha256"], f"recorded result was modified: {path}")
            runs.append(read(path))
        return runs


    def runs(self, history=None):
        with ev.verification_batch():
            runs = self._records(history)
            for run in runs:
                if run["status"] == "success":
                    problems = ev.reuse_decision(run["execution"], run, source_workspace=self.root)
                    if problems["action"] != "reuse_scores":
                        run["evidence_issue"] = "; ".join(problems["reasons"])
        return runs

    @ev.verification_batch()
    def facts(self):
        history = self.history()
        runs = self.runs(history)
        return {**project(history, runs), "parent_pool_size": self.config.get("parent_pool_size", 8)}

    def candidate(self, candidate_id, scope="search", comparison_key=None):
        return self._candidate(self.facts(), candidate_id, scope, comparison_key)

    @staticmethod
    def _candidate(facts, candidate_id, scope="search", comparison_key=None):
        rows = [r for r in facts["candidates"] if r["candidate_id"] == candidate_id and r.get("scope") == scope
                and r.get("valid") and (comparison_key is None or r["comparison_key"] == comparison_key)]
        require(len(rows) == 1, "select one complete real candidate version and comparison_key; no latest/best-cell guessing")
        return rows[0]

    def settle(self, candidate_ids):
        with locked(self.root):
            facts = self.facts()
            rows = [r for r in facts["candidates"] if r["candidate_id"] in candidate_ids and r.get("scope") == "search"]
            require(rows and all(r.get("valid") or r.get("status") == "fail" for r in rows), "settle completed candidates or genuine engineering failures only")
            require(set(candidate_ids) == {r["candidate_id"] for r in rows}, "missing settlement candidates")
            identity = ev.digest(rows)
            old = next((s for s in facts["settlements"] if s["id"] == identity), None)
            if old:
                return old
            settlement = {"id": identity, "candidates": rows}
            append(self.root, "settlement", {"settlement": settlement})
        return settlement

    def analyze(self, candidate_ids, conclusion, questions=(), evidence=()):
        require(conclusion.strip(), "analysis must explain observations and limits")
        known = {p["proposal"]["candidate_id"] for p in self.history("proposal")}
        require(set(candidate_ids) <= known, "unknown analysis candidate")
        bound = ev.bind_artifacts(self.root, {str(i): p for i, p in enumerate(evidence)}) if evidence else {}
        analysis = {"analysis_id": uuid.uuid4().hex[:16], "attempt_id": "study", "candidate_ids": candidate_ids,
                    "scope": "full" if self.active_stop() else "search",
                    "hypothesis_analysis": conclusion, "future_research_directions": list(questions), "artifacts": bound}
        with locked(self.root):
            append(self.root, "analysis", {"analysis": analysis})
        return analysis

    def export(self, final_analysis=None):
        from generate_report import render
        facts = self.facts()
        delivery = self.delivery(facts, final_analysis)
        return render(self, facts, self._context(facts), delivery)

    def delivery(self, facts, final_analysis=None):
        """Check selected versions once; report formatting does not grant readiness."""
        from reviews import read_independent_review
        stop, issues, verified = self.active_stop(), [], []
        if not stop:
            issues.append("Search-stop decision is missing")
        elif stop["source"] == "autonomous":
            try:
                proof = stop["proof"]
                read_independent_review(self.root, proof["report_path"],
                                        log_root=proof["log_root"], saved_proof=proof)
            except ev.EvidenceError as exc:
                issues.append(f"Search-stop review no longer valid: {exc}")
        elif stop["source"] == "user":
            try:
                source = stop["proof"]["instruction"]["source"]
                require(ev.file_digest(ev._file(self.root, source["path"])) == source["sha256"],
                        "user stop source changed after acceptance")
            except ev.EvidenceError as exc:
                issues.append(str(exc))
        full_planned = ["full" in d for d in self.config["datasets"].values()]
        full_key = None
        if any(full_planned):
            try:
                full_key = ev.digest(self.protocol("full"))
            except (ev.EvidenceError, KeyError) as exc:
                issues.append(f"planned Full protocol unavailable: {exc}")
        for selected in stop["selected"] if stop else []:
            try:
                actual = self._candidate(facts, selected["candidate_id"], comparison_key=selected["comparison_key"])
                require(actual["method_identity"] == selected["method_identity"] and actual["vector"] == selected["vector"],
                        f"selected Search evidence changed: {selected['candidate_id']}")
                final = self._candidate(facts, selected["candidate_id"], scope="full", comparison_key=full_key) if any(full_planned) else actual
                require(final["method_identity"] == selected["method_identity"], "final method differs from selected Search version")
                verified.append(final)
            except ev.EvidenceError as exc:
                issues.append(f"{selected['candidate_id']}: {exc}")
        analysis = ev.bind_artifacts(self.root, {"final_analysis": final_analysis}) if final_analysis else {}
        if not analysis:
            issues.append("final analysis with claims, limitations and necessary supplements is missing")
        return {"ready_for_delivery": not issues, "issues": issues, "stop": stop,
                "final_versions": verified, "full_comparison_key": full_key, "final_analysis": analysis}

    def context(self, query="", seed=0, count=1, parent_ids=(), comparison_key=None, max_chars=16000, full=False):
        result = self._context(self.facts(), query, seed, count, parent_ids, comparison_key, max_chars)
        return result if full else compact_context(result, query=query, parent_ids=parent_ids,
                         comparison_key=comparison_key, max_chars=max_chars)

    @staticmethod
    def _context(facts, query="", seed=0, count=1, parent_ids=(), comparison_key=None, max_chars=16000):
        population = search_view(facts, seed=seed, count=count)
        groups = [g for g in population["groups"] if comparison_key is None or g["comparison_key"] == comparison_key]
        require(comparison_key is None or groups, "unknown comparison_key")
        parents = parent_ids or [p for g in groups for p in g["parent_ids"]]
        memory = build_memory(facts, parent_ids=parents, query=query, comparison_key=comparison_key, max_chars=max_chars)
        return {"population": population, "memory": memory}

    def inspect(self, candidate_id, scope="search", comparison_key=None):
        memory = build_memory(self.facts())
        return [{**r, "analyses": [memory["analyses"][a] for a in r["analyses"]]}
                for r in memory["occurrences"] if r["candidate_id"] == candidate_id
                and r.get("scope") == scope and (comparison_key is None or r.get("comparison_key") == comparison_key)]

    @ev.verification_batch()
    def restore(self, candidate_id, destination, branch, comparison_key=None):
        # Verify all evidence once per operation; never retain a cross-call cache.
        facts = self.facts()
        candidate = self._candidate(facts, candidate_id, comparison_key=comparison_key)
        population = search_view(facts, seed=0, count=1)
        require(any(candidate_id in g["eligible_parent_ids"] and g["comparison_key"] == candidate["comparison_key"] for g in population["groups"]), "parent needs comparable measured evidence and valid restorable lineage")
        binding = self.binding(candidate_id)
        captures = [r["execution"] for r in facts["runs"] if r["result_path"] in candidate["evidence"]]
        ev.verify_revision_files(binding["code_root"], candidate["revision"], captures)
        return ev.restore_parent(binding["code_root"], candidate["revision"], destination, branch=branch)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study")
    parser.add_argument("action", choices=["init", "resume", "propose", "bind", "prepare", "run", "settle", "analyze", "context", "inspect", "restore", "stop-request", "finish", "export"])
    parser.add_argument("--input", help="JSON object of named API arguments (or config for init)")
    args = parser.parse_args()
    data = read(args.input) if args.input else {}
    if args.action == "init":
        Study.init(args.study, data)
        result = {"study": str(Path(args.study).resolve())}
    else:
        study = Study(args.study)
        if args.action in ("stop-request", "finish"):
            from reviews import stop_request, finish
            result = (stop_request if args.action == "stop-request" else finish)(study, **data)
        elif args.action == "export":
            result = study.export(**data)
        else:
            result = getattr(study, args.action.replace("-", "_"))(**data)
    if args.action == "context" and not data.get("full"):
        print(compact_json(result))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
