"""Rebuildable research memory, independent of routing and experiment validity.

The caller supplies existing candidate, run and analysis facts. This module does
not read files, decide promotion, or turn a hypothesis verdict into measured evidence.
Intervention grouping is normalized exact matching, not semantic inference.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
import re


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _rows(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _normalized(value):
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    if isinstance(value, dict):
        return {str(key): _normalized(raw) for key, raw in value.items()}
    if isinstance(value, list):
        return [_normalized(raw) for raw in value]
    return value


def _identity(row):
    change = {key: _normalized(row[key]) for key in ("intervention", "mechanism")
              if row.get(key) not in (None, "", {}, [])}
    if not change:
        change = {"hypothesis": _normalized(row.get("hypothesis") or row["candidate_id"])}
    return hashlib.sha256(_json(change).encode("utf-8")).hexdigest()


def _context(row):
    return str(row.get("scope") or "unspecified"), str(row.get("comparison_key") or "")


def _same_version(left, right):
    if "valid" in left and "valid" in right and any(
            bool(left.get(key)) != bool(right.get(key)) for key in ("execution_version", "method_identity")):
        # A legacy measured projection is not a proposal awaiting enrichment.
        # Joining it would transplant the current version into old evidence.
        return False
    captured = [key for key in ("execution_version", "method_identity") if left.get(key) and right.get(key)]
    if captured:
        return all(left[key] == right[key] for key in captured)
    return not left.get("revision") or not right.get("revision") or left["revision"] == right["revision"]


def _occurrences(facts):
    """The facts adapter owns measurements; settlements supply ordering only."""
    rows = deepcopy(_rows(facts.get("candidates")))
    proposal_order = {(r.get("attempt_id"), r["candidate_id"]): i
                      for i, r in enumerate(_rows(facts.get("proposals")) or rows)}
    for row in rows:
        history = [s for s in _rows(facts.get("settlements"))
                   if any(c.get("candidate_id") == row.get("candidate_id")
                          and c.get("attempt_id") == row.get("attempt_id")
                          and _context(c) == _context(row) and _same_version(c, row)
                          for c in _rows(s.get("candidates")))]
        row["settlement_ids"] = [s["id"] for s in history]
        row["settlement_order"] = next((i for i, s in enumerate(facts.get("settlements", []), 1)
                                        if s in history), 0)
        row["candidate_order"] = proposal_order.get((row.get("attempt_id"), row["candidate_id"]), 0)
    return rows


def _linked(record, row):
    # A stable method may have many candidates in one Attempt. The facts adapter
    # supplies candidate identities; a method-only or Attempt-only link is unsafe.
    identity_matches = (row.get("candidate_id") == record["candidate_id"]
                        or record["candidate_id"] in (row.get("candidate_ids") or []))
    if not (identity_matches and row.get("attempt_id") == record.get("attempt_id")
            and all(not row.get(key) or not record.get(key) or row[key] == record[key]
                    for key in ("scope", "method_id"))):
        return False
    evidence = {value for value in record.get("evidence", []) if isinstance(value, str)}
    if (row.get("comparison_key") and record.get("comparison_key")
            and row["comparison_key"] != record["comparison_key"]) or not _same_version(record, row):
        return False
    if (record.get("execution_version") and row.get("execution_version") and "evidence" in record
            and row.get("result_path") and row.get("status") == "success"):
        # Same code can be run with different settings. Only the factual
        # adapter's actual evidence set contributes to this measured version.
        return row["result_path"] in evidence
    return True


def _measured_items(items):
    """Retain explicitly supplied measurements, not prose or support labels."""
    return [deepcopy(item) for item in items if isinstance(item, dict)
            and item.get("kind", "mechanism") == "mechanism"
            and any(_number(item.get(key)) for key in ("estimate", "value", "reported_value"))]


def _observations(runs):
    """Quoted run measurements, never pooled into a cross-protocol result."""
    return [{**{key: deepcopy(run[key]) for key in
                ("run_name", "dataset_id", "scope", "comparison_key", "execution_version", "result_path", "source")
                if key in run}, "metric_id": metric["metric_id"], "reported_value": metric["reported_value"]}
            for run in runs if run.get("status") == "success" and not run.get("evidence_issue") and (run.get("execution") or {}).get("verified")
            for metric in _rows(run.get("metrics")) if metric.get("metric_id") and _number(metric.get("reported_value"))]


def _describe(record, facts):
    record = deepcopy(record)
    runs = [row for row in _rows(facts.get("runs")) if _linked(record, row)]
    analyses = [row for row in _rows(facts.get("analyses"))
                if _linked(record, row) and (not row.get("experiment_ids")
                    or set(row["experiment_ids"]) & {run.get("experiment_id") for run in runs})]
    vector = {key: value for key, value in (record.get("vector") or {}).items() if _number(value)}
    objectives = record.get("objectives") or (facts.get("objectives") if record.get("attempt_id") == facts.get("active_attempt_id") else {}) or {}
    valid = (record.get("valid") is True and bool(vector)
             and all(direction in ("higher", "lower") for direction in objectives.values()))
    run_statuses = {str(row.get("status") or "unknown") for row in runs}
    execution_status = ("success" if "success" in run_statuses else "fail" if "fail" in run_statuses
                        else "incomplete" if runs else "not_run")
    selected = record.get("selected") is True or bool(runs) or valid
    current = record.get("attempt_id") == facts.get("active_attempt_id")
    observations = _observations(runs)
    record.update(vector=vector, scientific_result_valid=valid, selected=selected,
                  runs=runs, analyses=analyses, intervention_identity=_identity(record),
                  research_membership="current" if current else "historical",
                  objectives=deepcopy(objectives), execution_status=execution_status,
                  measurement_status="measured" if valid or observations else "not_measured")
    record["status_class"] = ("tested" if valid else "attempted_unresolved" if selected else "active_deferred")
    raw_evidence = _rows(record.get("evidence")) + [item for run in runs for item in _rows(run.get("evidence"))]
    measurements = _measured_items(raw_evidence)
    questions = sorted({str(question).strip() for question in record.get("questions", []) if str(question).strip()})
    if selected and not valid:
        questions.append("Resolve comparison/coverage issues using the retained observations; measurements alone do not establish a scientific negative."
                         if observations else "Obtain a valid comparable result; execution failures are not scientific negatives.")
    record["evidence_summary"] = {
        "engineering": {"status": execution_status, "run_statuses": sorted(run_statuses),
                        "comparison_issues": deepcopy(record.get("issues", []))},
        "mechanism": {"status": "measured" if measurements else "not_measured", "measurements": measurements},
        "effect_and_uncertainty": {"status": "measured" if valid else "measured_unresolved" if observations else "not_measured",
                                   "values": vector if valid else {}, "comparisons": [],
                                   "verified_observations": observations,
                                   "sample_summary": deepcopy(record.get("sample_summary") or {}) if valid else {}},
        "next_evidence": questions,
    }
    record["sources"] = sorted({str(row[key]) for row in [record, *runs, *analyses]
                                for key in ("source", "proposal_source") if row.get(key)})
    return record


def _comparisons(records):
    for record in records:
        if not record["scientific_result_valid"] or not all(_context(record)) or _context(record)[0] == "unspecified":
            continue
        effects = record["evidence_summary"]["effect_and_uncertainty"]["comparisons"]
        for reference in records:
            kinds = []
            if reference["candidate_id"] == record.get("parent_id"):
                kinds.append("parent")
            if reference.get("role") in ("baseline", "control"):
                kinds.append("external_baseline")
            if (not kinds or reference is record or not reference["scientific_result_valid"]
                    or reference.get("attempt_id") != record.get("attempt_id")
                    or _context(reference) != _context(record)):
                continue
            for objective in sorted(record["vector"].keys() & reference["vector"].keys()):
                direction = record["objectives"].get(objective)
                if direction not in ("higher", "lower") or reference["objectives"].get(objective) != direction:
                    continue
                delta = record["vector"][objective] - reference["vector"][objective]
                effects.append({"objective": objective, "direction": direction,
                                "candidate_value": record["vector"][objective], "reference_value": reference["vector"][objective],
                                "directional_delta": delta if direction == "higher" else -delta,
                                "candidate_samples": deepcopy(record.get("sample_summary", {}).get(objective)),
                                "reference_samples": deepcopy(reference.get("sample_summary", {}).get(objective)),
                                "reference_id": reference["candidate_id"], "reference_kinds": kinds,
                                "reference_attempt_id": reference.get("attempt_id"), "reference_sources": reference["sources"]})
        # Uncertainty is quoted only when supplied with a measurement, never
        # manufactured from repeats, a claim verdict or a directional delta.
        evidence = _rows(record.get("evidence")) + [item for run in record["runs"] for item in _rows(run.get("evidence"))]
        record["evidence_summary"]["effect_and_uncertainty"]["reported_uncertainty"] = [
            deepcopy(item) for item in evidence
            if isinstance(item.get("uncertainty"), (dict, list)) or any(_number(item.get(key)) for key in ("lower_bound", "upper_bound"))]


def _recency(record):
    # These ordinals are derived from supplied ledger order, never persisted as
    # a second round/state machine or inferred from an Attempt's spelling.
    return record["settlement_order"], record["candidate_order"]


def _group(records):
    groups = {"active_deferred": [], "attempted_unresolved": [], "tested": []}
    identities = {}
    for index, record in enumerate(records):
        identities.setdefault(record["intervention_identity"], []).append(index)
    for identity, occurrences in sorted(identities.items()):
        ordered = sorted(occurrences, key=lambda i: (_recency(records[i]), str(records[i]["candidate_id"]), _context(records[i])))
        latest_by_attempt = {records[i].get("attempt_id"): i for i in ordered}
        current = [i for i in ordered if records[i]["research_membership"] == "current"]
        statuses = {records[i]["status_class"] for i in ordered}
        status = next(name for name in ("tested", "attempted_unresolved", "active_deferred") if name in statuses)
        group = {"intervention_identity": identity, "identity_source": "normalized_scientific_change",
                 "status": status, "aliases": sorted({records[i]["candidate_id"] for i in ordered}),
                 "occurrences": ordered,
                 "latest": current[-1] if current else ordered[-1] if len(latest_by_attempt) == 1 else None,
                 "latest_by_attempt": latest_by_attempt}
        groups[status].append(group)
    return groups


def _brief(record):
    effects = record["evidence_summary"]["effect_and_uncertainty"]["comparisons"]
    return {**{key: deepcopy(record.get(key)) for key in
               ("candidate_id", "parent_id", "scope", "comparison_key", "hypothesis", "mechanism", "intervention", "falsifier",
                "status_class", "execution_status", "scientific_result_valid", "vector")},
            "questions": record["evidence_summary"]["next_evidence"],
            "analysis_ids": record["analyses"],
            "comparisons": {reference: {c["objective"]: c["directional_delta"] for c in effects if c["reference_id"] == reference}
                            for reference in dict.fromkeys(c["reference_id"] for c in effects)}}


def _excerpt(value, limit):
    """Quote actual content; never replace scientific prose with inferred lessons."""
    if limit is None:
        return value
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "… [excerpt; inspect for full text]"
    if isinstance(value, list):
        return [_excerpt(v, limit) for v in value]
    if isinstance(value, dict):
        return {k: _excerpt(v, limit) for k, v in value.items()}
    return value


def _select_context(records, analyses, *, parent_ids, query, max_chars, scope, comparison_key):
    """Project useful experience; derive priorities without another fact store."""
    if max_chars < 1024:
        raise ValueError("max_chars must be at least 1024")
    eligible = [r for r in records if r.get("scope") == scope and
                (comparison_key is None or r.get("comparison_key") in (None, "", comparison_key))]
    current = [r for r in eligible if r["research_membership"] == "current"]
    parents = [r for r in current if r["candidate_id"] in parent_ids and r.get("selection_eligible", True)]
    terms = set(re.findall(r"\w+", query.casefold()))
    notes = {a: {"conclusion": analysis.get("hypothesis_analysis"),
                 "questions": analysis.get("future_research_directions", [])}
             for a, analysis in analyses.items()}
    tokens = {a: terms.intersection(re.findall(r"\w+", _json(note).casefold())) for a, note in notes.items()} if terms else {}
    signals, mechanisms = {}, {}
    parent_rows = {id(r) for r in parents}
    for row in eligible:
        key = id(row)
        text = terms.intersection(re.findall(r"\w+", _json({k: row.get(k) for k in
                   ("candidate_id", "parent_id", "hypothesis", "mechanism", "intervention", "falsifier", "questions")}).casefold())) if terms else set()
        for a in row["analyses"]:
            text.update(tokens.get(a, ()))
        evidence = row["evidence_summary"]
        # Questions are retained scientific prose, not automatic failure-repair prompts.
        signals[key] = (len(terms & text), bool(row.get("questions") or any(notes[a]["questions"] for a in row["analyses"])),
                        row["scientific_result_valid"], bool(evidence["mechanism"]["measurements"]),
                        bool(evidence["effect_and_uncertainty"].get("reported_uncertainty")))
        mechanisms[key] = _json(_normalized(row.get("mechanism")))
    pool = [r for r in eligible if r["research_membership"] == "current" or signals[id(r)][0]]
    ranked = sorted(pool, key=lambda r: (id(r) in parent_rows, signals[id(r)], _recency(r)), reverse=True)
    ordered, covered, seen = [], set(), set()
    for row in parents + [next((r for r in ranked if signals[id(r)][0]), None),
                          next((r for r in ranked if signals[id(r)][1]), None)] + [
            next((r for r in ranked if r["status_class"] == category), None)
            for category in ("tested", "attempted_unresolved", "active_deferred")]:
        if row is not None and id(row) not in seen:
            ordered.append(row)
            seen.add(id(row))
            covered.add(mechanisms[id(row)])
    for row in ranked:
        mechanism = mechanisms[id(row)]
        if mechanism not in covered:
            ordered.append(row)
            seen.add(id(row))
            covered.add(mechanism)
    priority_count = len(ordered)
    ordered += [r for r in ranked if id(r) not in seen]
    result = {"scope": scope, "comparison_key": comparison_key, "items": [], "findings": {},
              "total": len(pool), "omitted": len(pool),
              "scientific_summary_count": 0, "locator_only_count": 0, "detail_required_count": 0,
              "missing_parent_ids": sorted(set(parent_ids) - {r["candidate_id"] for r in parents}),
              "detail": "Read findings by analysis_id. Excerpts and locators require inspect before relying on missing conclusions; narrow the protocol/query or request parents separately if needed."}
    if len(_json(result)) > max_chars:
        raise ValueError("parent/filter identifiers exceed max_chars; request fewer parents")
    for index, row in enumerate(ordered):
        relevance, pending, measured, mechanism, uncertainty = signals[id(row)]
        reasons = [name for name, present in (("measured_mechanism", mechanism), ("reported_uncertainty", uncertainty)) if present]
        full = {"reason": "selected_parent" if id(row) in parent_rows else "relevant_history" if relevance
                else "open_direction" if pending or row["status_class"] != "tested" else "mechanism_history",
                **_brief(row)}
        if reasons:
            full["selection_reasons"] = reasons
        for limit in (None, 600, 240, 100, 40, 0):
            trial = {**result, "items": list(result["items"]), "findings": dict(result["findings"])}
            if limit == 0:
                if id(row) not in parent_rows:
                    break  # Omit an unshown record rather than count an ID as delivered knowledge.
                item = {k: full[k] for k in ("candidate_id", "scope", "comparison_key", "reason", "status_class")}
                item.update(detail_required=True, knowledge_coverage="locator_only")
            else:
                item = {k: _excerpt(v, limit) if k in ("hypothesis", "mechanism", "intervention", "falsifier", "questions")
                        else deepcopy(v) for k, v in full.items()}
                needed = {a: notes[a]
                          for a in item["analysis_ids"] if a not in trial["findings"]}
                findings = {a: {k: _excerpt(v, limit) if k in ("conclusion", "questions") else v
                                for k, v in finding.items()} for a, finding in needed.items()}
                trial["findings"].update(findings)
                partial = item != full or findings != needed or any(
                    trial["findings"].get(a, {}).get("detail_required") for a in item["analysis_ids"])
                for a in findings:
                    if findings[a] != needed[a]:
                        trial["findings"][a]["detail_required"] = True
                item.update(detail_required=partial, knowledge_coverage="excerpt" if partial else "complete")
            trial["items"].append(item)
            trial["omitted"] -= 1
            trial["locator_only_count"] += limit == 0
            trial["scientific_summary_count"] += limit != 0
            trial["detail_required_count"] += item["detail_required"]
            size = len(_json(trial))
            if limit != 0 and priority_count - index > 1 and size - len(_json(result)) > (max_chars - len(_json(result))) / (priority_count - index):
                continue  # A long first result must not consume all later experience.
            if size <= max_chars:
                result = trial
                break
    return result


def build_memory(facts: dict, *, parent_ids=(), query="", max_chars=16000,
                 scope="search", comparison_key=None) -> dict:
    """Rebuild full evidence once; groups use occurrence indices, context is bounded."""
    records = [_describe(row, facts) for row in _occurrences(facts)]
    _comparisons(records)
    for record in records:
        record["runs"] = [{k: r[k] for k in ("run_id", "run_name", "result_path", "source", "status", "error", "evidence_issue")
                           if k in r} for r in record["runs"]]
    analyses = {}
    for record in records:
        ids = []
        for analysis in record["analyses"]:
            aid = analysis.get("analysis_id") or hashlib.sha256(_json(analysis).encode()).hexdigest()
            if aid in analyses and analyses[aid] != analysis:
                raise ValueError(f"conflicting analysis identity: {aid}")
            if aid not in analyses:
                analyses[aid] = deepcopy(analysis)
            ids.append(aid)
        record["analyses"] = list(dict.fromkeys(ids))
    groups = _group(records)
    context = _select_context(records, analyses, parent_ids=set(parent_ids), query=str(query),
                              max_chars=int(max_chars), scope=scope, comparison_key=comparison_key)
    return {"format": 3, "groups": groups, "occurrences": records, "analyses": analyses, "context": context,
            "summary": {"occurrences": len(records), "directions": sum(map(len, groups.values())),
                        **{name: len(rows) for name, rows in groups.items()}}}


def memory_context(memory, *, parent_ids=(), query="", max_chars=16000,
                   scope="search", comparison_key=None):
    """Rebudget an already rebuilt view without rereading or reinterpreting facts."""
    return _select_context(memory["occurrences"], memory["analyses"],
                           parent_ids=set(parent_ids), query=str(query),
                           max_chars=max_chars, scope=scope, comparison_key=comparison_key)
