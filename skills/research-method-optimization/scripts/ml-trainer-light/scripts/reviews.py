"""Independent autonomous Search-stop review; user/budget stops remain distinct."""
from datetime import datetime, timezone

import evidence as ev
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping

from evidence import EvidenceError, _file, file_digest
from research_state import append, locked, read, write


def require(condition, message):
    if not condition:
        raise ev.EvidenceError(message)


def search_evidence(study):
    return _current_evidence(study, study.facts())


def _current_evidence(study, facts):
    evidence = _search_evidence(facts)
    continuation = study.continuation()
    if continuation:
        evidence["continuation"] = continuation
    return evidence


def _search_evidence(facts):
    return {key: [r for r in facts[key] if r.get("scope", "search") == "search"]
            for key in ("proposals", "candidates", "runs", "settlements", "analyses")}


def stop_request(study, candidate_ids, rationale, conclusion, comparison_key=None):
    require(conclusion in ("supported", "unmet"), "conclusion must be supported or unmet")
    require(rationale.strip(), "explain why ending innovation is justified")
    require(not study.active_stop(), "Search already stopped")
    facts = study.facts()
    selected = [study._candidate(facts, cid, comparison_key=comparison_key) for cid in candidate_ids]
    require(selected, "select real versions for final verification/delivery, including honest unmet studies")
    running = {r["plan"]["run_id"] for r in study.history("launch")} - {r["run_id"] for r in facts["runs"]}
    require(not running, f"launched runs have no terminal evidence: {sorted(running)}")
    evidence = _current_evidence(study, facts)
    continuation = evidence.get("continuation")
    request = {"kind": "search_stop", "goal": continuation["goal"] if continuation else study.config["goal"],
               "task_contract": study.config["task_contract"], "objectives": study.config["objectives"], "rationale": rationale,
               "conclusion": conclusion, "selected": selected, "evidence_hash": ev.digest(evidence)}
    request["summary"] = study._context(facts, comparison_key=comparison_key)["memory"]["context"]
    request["candidate_index"] = [{k: r.get(k) for k in ("candidate_id", "parent_id", "comparison_key", "status", "valid")}
                                  for r in facts["candidates"] if r.get("scope") == "search"]
    if continuation:
        request["continuation"] = continuation
    request["task"] = ("Independently inspect the cited Search evidence and goal, including the latest literal user instruction in continuation when present. Do not substitute a narrower parent-framed question for the user's goal. Check substantive exploration, trustworthy gains or sufficiently explored negative findings, pending promising directions, and the proposed real versions. "
                       "Default to continuing useful innovation within the user's complete allowed task. In findings, distinguish the user's actual end conditions, completion of a local branch, and evidence for ending the overall research. Do not invent a gain target, time budget, trial quota or family quota. "
                       "Assess: (1) the full goal, constraints and actual end conditions, and whether they are supported or still unconfirmed; (2) comparable gains, contrary evidence and uncertainty, naming decisive candidates and real versions; (3) substantive mechanism coverage rather than counts of seeds, retries, cache reads or variants of one family; (4) deferred, unexecuted and unresolved directions in Memory, including credible directions absent from the main Agent's shortlist; (5) evidence-based reasons each credible task-appropriate untested direction is not worth pursuing under the actual constraints; and (6) the most valuable feasible next step, or why the overall allowed space justifies stopping. "
                       "A completed branch, one gain, local negative results, a stable Pareto frontier or resolving previous reviewer objections cannot alone justify stopping. New mechanisms, other eligible parents, combinations and new roots remain within an open-ended task unless the user's actual boundary excludes them. Do not call them separate studies merely because they differ from the current parent. "
                       "Scope negative conclusions to the tested intervention and conditions; one fixed mapping or configuration does not refute its whole family, and engineering failures are not scientific negatives. Research responses may be non-monotonic. If only the current direction is refuted and a concrete feasible high-value alternative remains, recommend continuing or pivoting. "
                       "Support autonomous stopping when the user's actual end conditions are supported, or when substantive exploration and evidence-based treatment of remaining credible allowed directions justify an honest supported or unmet conclusion. Do not demand exhaustive search, global optimality or experimentation on abstract possibilities without evidence of value. "
                       "Keep Search selection separate from final confirmation. A condition that requires Full remains unconfirmed until Full; Search evidence may justify fixing a method for that confirmation without claiming the condition is already met. Missing Full or delivery artifacts alone is not a reason for further invention. Never inspect restricted Full labels, predictions or candidate scores to decide Search stopping. User and authorized-budget stopping are separate operational sources, not scientific saturation. "
                       "Use the generated summary and inspect cited source records as needed. Extract JSON/CSV/array facts with code; do not delegate field extraction. Do not reserve time for deliverables outside the user task. "
                       "Return one JSON object: verdict PASS/FAIL, request_id, findings, limitations. A PASS permits ending Search, not scientific success or completed Full. Read-only review.")
    request["review_policy"] = ev.digest(request["task"])
    request["request_id"] = ev.digest({k: v for k, v in request.items() if k != "task"})
    path = study.root / f"reviews/{request['request_id'][:20]}.json"
    require(not path.exists() or read(path)["request_id"] == request["request_id"], "stop-request filename collision")
    write(path, request)
    return request


def finish(study, request_id, source, report=None, log_root=None,
           instruction_path=None, quote=None, reserve_seconds=0, budget_reason=None):
    path = study.root / f"reviews/{request_id[:20]}.json"
    request = read(ev._file(study.root, path if path.exists() else f"reviews/{request_id}.json"))
    require(request["request_id"] == request_id, "request ID mismatch")
    if "review_policy" in request:
        require(ev.digest(request["task"]) == request["review_policy"], "review task changed after preparation")
    raw = {k: v for k, v in request.items() if k not in ("request_id", "task")}
    require(ev.digest(raw) == request_id, "stop request changed after preparation")
    require(request["evidence_hash"] == ev.digest(search_evidence(study)), "Search evidence changed; request an updated review")
    proof = {}
    if source == "autonomous":
        require(report, "autonomous Search-stop requires a real independent review")
        proof, answer, trace = read_independent_review(study.root, report, log_root=log_root)
        answer = _json_answer(answer)
        require(isinstance(answer, dict) and answer.get("request_id") == request_id, "stop review must bind the exact request")
        require(request_id in str(trace.get("task", "")), "review request absent from native delegated task")
        require(str(answer.get("verdict", "")).upper() == "PASS" and answer.get("findings"), "review did not support ending Search; inspect findings")
        proof.update(answer=answer)
    elif source == "user":
        require(instruction_path and quote, "user stop requires a source instruction and its literal quote")
        instruction = ev._file(study.root, instruction_path)
        require(quote in instruction.read_text(encoding="utf-8-sig"), "stop quote is absent from source")
        proof = {"instruction": ev.bind_artifacts(study.root, {"source": str(instruction)}), "quote": quote}
    elif source == "budget":
        seconds = study.config.get("budget_seconds")
        require(isinstance(seconds, (int, float)) and seconds > 0, "no user-authorized budget recorded at study initialization")
        require(0 <= reserve_seconds <= seconds and budget_reason, "explain the remaining Full/handoff time reserve")
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(study.config["created_at"])).total_seconds()
        require(seconds - elapsed <= reserve_seconds, "budget does not yet justify this reserved closeout")
        proof = {"budget_seconds": seconds, "elapsed_seconds": elapsed, "reserve_seconds": reserve_seconds, "reason": budget_reason}
    else:
        raise ev.EvidenceError("stop source must be autonomous, user or budget")
    decision = {"request_id": request_id, "source": source, "proof": proof,
                "selected": request["selected"], "conclusion": request["conclusion"], "rationale": request["rationale"]}
    with locked(study.root):
        require(not study.active_stop(), "Search already stopped")
        require(request["evidence_hash"] == ev.digest(search_evidence(study)), "Search changed while reviewing")
        append(study.root, "stop", decision)
    return decision


def _json_answer(text: str) -> Any:
    text = text.strip()
    blocks = re.findall(r"```(?:json)?\s*\n([\s\S]*?)\n```", text)
    if blocks:
        outside = re.sub(r"```(?:json)?\s*\n[\s\S]*?\n```", "", text)
        if len(blocks) != 1 or re.search(r"[{}]|\b(?:PASS|FAIL)\b", outside, re.I):
            raise EvidenceError("ambiguous review delivery; finalize one original assessment")
        text = blocks[0]
    answer = json.loads(text)
    if isinstance(answer, dict) and set(answer) == {"inspection_report"}:
        answer = answer["inspection_report"]
    return answer


def read_independent_review(workspace: str | Path, report_path: str | Path, *,
                            log_root: str | Path | None = None,
                            saved_proof: Mapping[str, Any] | None = None) -> tuple[dict, str, dict]:
    """Return verified provenance and the original assessment, not a verdict.

    Initial external reports require the native task context. Later readers
    use the accepted locator and digest, never today's task or a directory scan.
    """
    root = Path(workspace).resolve()
    try:
        source = Path(saved_proof.get("report_root", root)) if saved_proof is not None else root
        report = (source / report_path).resolve()
        if saved_proof is None and not report.is_relative_to(root / "subagent_reports"):
            native_root = os.environ.get("COPANION_WORKSPACE_ROOT")
            if not native_root:
                raise ValueError("external report requires the native COPANION_WORKSPACE_ROOT context")
            source = Path(native_root)
        if not source.is_absolute():
            raise ValueError("report_root must be an absolute native workspace path")
        source = source.resolve()
        if not report.is_relative_to(source / "subagent_reports"):
            raise ValueError(f"report escapes declared root {source / 'subagent_reports'}: {report}")
        report = _file(source / "subagent_reports", report)
        raw_bytes = report.read_bytes()
        report_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        raw = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n")
        header, answer_text = raw.rsplit("\n## Final Answer\n", 1)
        metadata = dict(re.findall(r"^- ([^:\n]+): (.*)$", header, re.MULTILINE))
        receipt_path = _file(source / "subagent_reports", report.with_suffix(report.suffix + ".receipt.json"))
        receipt = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
        logged_path = Path(metadata["Full log"].replace("\\", "/"))
        log_base = Path(log_root).resolve() if log_root else next(
            p for p in logged_path.parents if p.name == "agent-logs").resolve()
        if log_base.name != "agent-logs":
            raise ValueError("log_root must be the framework's agent-logs directory, not a synthesized review directory")
        if not logged_path.is_relative_to(log_base) and "agent-logs" in logged_path.parts:
            suffix = logged_path.parts[logged_path.parts.index("agent-logs") + 1:]
            logged_path = log_base.joinpath(*suffix)
        log = _file(log_base, logged_path)
        log_bytes = log.read_bytes()
        trace = json.loads(log_bytes)
        log_sha256 = hashlib.sha256(log_bytes).hexdigest()
        if not all(isinstance(value, Mapping) for value in (receipt, trace)):
            raise ValueError("review receipt and trace must be JSON objects")
    except (OSError, KeyError, TypeError, ValueError, StopIteration) as exc:
        raise EvidenceError(f"review requires the framework report, receipt and full log: {exc}. "
                            "Check the native call's returned report_path and original task output; correct the "
                            "locator or delivery problem before requesting another scientific review. "
                            "Do not create or edit a report, receipt or log yourself.") from exc
    errors = []
    if receipt.get("kind") != "copanion_subagent_report_receipt" or receipt.get("version") != 2:
        errors.append("review is not a framework subagent report")
    if metadata.get("Mode") != "read-only" or receipt.get("mode") != "read-only":
        errors.append("reviewer must be independently delegated read-only")
    if receipt.get("report_sha256") != report_sha256 or receipt.get("full_log_sha256") != log_sha256:
        errors.append("framework report or durable log changed after review")
    if saved_proof is not None and saved_proof.get("report_sha256") != report_sha256:
        errors.append("review no longer matches its recorded evidence; do not replace the accepted report or digest")
    if trace.get("success") is not True:
        errors.append("reviewer did not complete successfully; inspect this native task's runtime/finalization "
                      "failure before retrying. PASS text alone does not establish a completed review")
    receipt_report = Path(str(receipt.get("report_path", "")))
    if receipt.get("full_log_path") != metadata.get("Full log") or receipt_report.name != report.name or (source != root and (
                not receipt_report.is_absolute() or receipt_report.resolve() != report)):
        errors.append("native receipt does not identify this report and its logged child execution")
    if not any(isinstance(action, Mapping) and action.get("tool_name") in {"read_file", "execute_command"}
               for action in (trace.get("action_history") or [])):
        errors.append("review log contains no evidence inspection; a synthesized verdict/log is not an independent review")
    if not answer_text.strip():
        errors.append("reviewer returned no assessment; inspect the native delivery, not the method's quality")
    outcome = str(trace.get("outcome", "")).replace("\r\n", "\n").strip()
    if outcome != answer_text.strip():
        # Native JSON reports may add a code fence around the saved answer.
        try:
            same = _json_answer(outcome) == _json_answer(answer_text)
        except (ValueError, TypeError):
            same = False
        if not same:
            errors.append("review report differs from independently logged outcome")
    if errors:
        raise EvidenceError("; ".join(errors) + ". Preserve the original report, receipt and log; "
                            "do not rewrite evidence to make it pass.")
    proof = {"report_path": report.relative_to(source).as_posix(), "report_sha256": report_sha256,
             "log_root": str(log_base)}
    if source != root:
        proof["report_root"] = str(source)
    return proof, answer_text, trace

