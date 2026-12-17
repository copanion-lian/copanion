"""Validate claim dispositions against executed evidence."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from collections import defaultdict
import math
from typing import Any, Iterable, Mapping

from .evidence import (
    EvidenceFinding,
    _explicit_path_issue,
    _file_binding_issue,
    _load_jsonl,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass(frozen=True)
class ClaimAuditPaths:
    """Caller-resolved artifacts used to validate empirical claim dispositions."""

    workspace_root: Path
    contract: Path
    claim_audit: Path
    coverage_report: Path
    statistics_manifest: Path
    results: tuple[Path, ...]


def validate_claim_audit(
    paths: ClaimAuditPaths,
    *,
    evidence_findings: Iterable[EvidenceFinding] = (),
) -> list[EvidenceFinding]:
    """Validate a claim audit against explicitly supplied evidence artifacts."""
    root = paths.workspace_root.resolve()
    contract_path = paths.contract
    explicit_paths = (
        (contract_path, "claim contract"),
        (paths.claim_audit, "claim audit"),
        (paths.coverage_report, "coverage report"),
        (paths.statistics_manifest, "statistics manifest"),
        *((path, "claim result artifact") for path in paths.results),
    )
    path_findings = [
        EvidenceFinding("block", "claim_input_unsafe", issue)
        for path, label in explicit_paths
        if (issue := _explicit_path_issue(root, path, label))
    ]
    if path_findings:
        return path_findings
    if not contract_path.is_file():
        return []
    try:
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [EvidenceFinding("block", "claim_contract_invalid", f"claim contract is unreadable: {exc}")]
    if not isinstance(contract, Mapping):
        return [EvidenceFinding(
            "block", "claim_contract_invalid",
            "claim contract must be a JSON object",
        )]
    audit_path = paths.claim_audit
    if not audit_path.is_file():
        return [EvidenceFinding(
            "block", "claim_audit_missing",
            f"empirical result analysis requires a claim audit: {audit_path}",
        )]
    try:
        value = json.loads(audit_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [EvidenceFinding("block", "claim_audit_invalid", f"claim audit is unreadable: {exc}")]
    rows = value.get("claims") if isinstance(value, Mapping) else None
    if not isinstance(rows, list):
        return [EvidenceFinding("block", "claim_audit_schema", "claim audit requires a claims array")]
    findings: list[EvidenceFinding] = []
    expected_hash = _sha256(contract_path)
    if value.get("schema_version") != 1 or value.get("contract_sha256") != expected_hash:
        findings.append(EvidenceFinding("block", "claim_audit_stale", "claim audit is not bound to the current contract"))
    evidence_blockers = [
        finding.message for finding in evidence_findings
        if finding.severity == "block"
    ]
    if evidence_blockers:
        findings.append(EvidenceFinding(
            "block", "claim_evidence_invalid",
            "current experiment evidence does not pass: " + " | ".join(evidence_blockers[:6]),
        ))
    coverage_path = paths.coverage_report
    coverage_hash = _sha256(coverage_path) if coverage_path.is_file() else ""
    if value.get("coverage_report_sha256") != coverage_hash:
        findings.append(EvidenceFinding(
            "block", "claim_audit_coverage_stale",
            "claim audit is not bound to the current coverage report",
        ))
    by_id = {
        str(row.get("claim_id")): row
        for row in rows if isinstance(row, Mapping) and row.get("claim_id")
    }
    required = {
        str(claim.get("claim_id")): claim
        for claim in (contract.get("claims") or [])
        if isinstance(claim, Mapping) and claim.get("claim_id")
    }
    audit_ids = [
        str(row.get("claim_id") or "")
        for row in rows if isinstance(row, Mapping)
    ]
    if (
        any(not claim_id for claim_id in audit_ids)
        or len(audit_ids) != len(set(audit_ids))
        or set(audit_ids) - set(required)
    ):
        findings.append(EvidenceFinding(
            "block", "claim_audit_ids_invalid",
            "claim audit IDs must be unique, nonempty, and declared by the contract",
        ))
    comparisons = {
        str(item.get("comparison_id")): item
        for item in (contract.get("comparisons") or [])
        if isinstance(item, Mapping) and item.get("comparison_id")
    }
    metric_directions = {
        str(item.get("metric_id")): str(item.get("direction") or "").lower()
        for item in (contract.get("metrics") or [])
        if isinstance(item, Mapping) and item.get("metric_id")
    }
    uncertainty_specs = {
        str(item.get("uncertainty_spec_id")): item
        for item in (contract.get("uncertainty_specs") or [])
        if isinstance(item, Mapping) and item.get("uncertainty_spec_id")
    }
    try:
        statistics = json.loads(
            paths.statistics_manifest.read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        statistics = {}
    statistics_entries = {
        str(item.get("uncertainty_spec_id")): item
        for item in (statistics.get("entries") or [])
        if isinstance(item, Mapping) and item.get("uncertainty_spec_id")
    }
    result_rows, _ = _load_jsonl(paths.results)
    submitted_results = result_rows
    for claim_id in sorted(required.keys() - by_id.keys()):
        findings.append(EvidenceFinding("block", "claim_audit_coverage", f"claim audit omits {claim_id}"))
    for claim_id, row in by_id.items():
        status = str(row.get("status") or "").lower()
        if status not in {"supported", "qualified", "unsupported", "untested"}:
            findings.append(EvidenceFinding("block", "claim_status_invalid", f"claim {claim_id} has invalid status"))
            continue
        contradictory = row.get("contradictory_results") or []
        receipt_issues: list[str] = []
        receipts = row.get("comparison_receipts")
        if not isinstance(receipts, list) or not receipts:
            receipt_issues.append("comparison receipts are missing")
        else:
            receipt_comparisons: set[str] = set()
            receipt_metrics: set[str] = set()
            for receipt in receipts:
                if not isinstance(receipt, Mapping):
                    receipt_issues.append("comparison receipt is not path/hash bound")
                    continue
                issue = _file_binding_issue(
                    root,
                    receipt.get("path"),
                    receipt.get("sha256"),
                    f"claim {claim_id} comparison receipt",
                )
                if issue:
                    receipt_issues.append(issue)
                    continue
                try:
                    receipt_payload = json.loads(
                        (root / str(receipt.get("path"))).read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError, ValueError):
                    receipt_issues.append("comparison receipt is unreadable JSON")
                    continue
                if (
                    receipt_payload.get("status") != "passed"
                    or receipt_payload.get("contract_sha256") != expected_hash
                    or receipt_payload.get("coverage_report_sha256") != coverage_hash
                ):
                    receipt_issues.append("comparison receipt is stale or unsuccessful")
                receipt_comparisons.add(str(receipt_payload.get("comparison_id") or ""))
                receipt_metrics.update(
                    str(item) for item in (receipt_payload.get("metric_ids") or [])
                )
        baseline_failures: list[str] = []
        claim = required.get(claim_id) or {}
        if not set(str(item) for item in claim.get("comparison_ids") or []) <= receipt_comparisons:
            receipt_issues.append("comparison receipts do not cover every claim comparison")
        if not set(str(item) for item in claim.get("required_metric_ids") or []) <= receipt_metrics:
            receipt_issues.append("comparison receipts do not cover every claim metric")
        if status == "supported":
            values: dict[tuple[str, str, str], list[float]] = defaultdict(list)
            for result in submitted_results:
                if claim_id not in (result.get("claim_ids") or []):
                    continue
                comparison_id = str(result.get("comparison_id") or "")
                role_id = str(result.get("cell_id") or result.get("baseline_id") or "")
                for metric_id, metric_value in (result.get("metrics") or {}).items():
                    try:
                        values[(comparison_id, role_id, str(metric_id))].append(float(metric_value))
                    except (TypeError, ValueError):
                        continue
            for comparison_id in claim.get("comparison_ids") or []:
                comparison = comparisons.get(str(comparison_id)) or {}
                method_roles = [str(item) for item in comparison.get("required_cells") or []]
                baseline_roles = [str(item) for item in claim.get("required_baseline_ids") or []]
                for metric_id in claim.get("required_metric_ids") or []:
                    direction = metric_directions.get(str(metric_id))
                    method_values = [
                        value
                        for role in method_roles
                        for value in values.get((str(comparison_id), role, str(metric_id)), [])
                    ]
                    baseline_values = [
                        value
                        for role in baseline_roles
                        for value in values.get((str(comparison_id), role, str(metric_id)), [])
                    ]
                    if not method_values or not baseline_values or direction not in {"higher", "lower"}:
                        baseline_failures.append(
                            f"{comparison_id}/{metric_id} lacks comparable method/baseline values"
                        )
                    elif claim.get("minimum_effect_rule") == "method_better_than_all_required_baselines":
                        if direction == "higher" and min(method_values) <= max(baseline_values):
                            baseline_failures.append(f"{comparison_id}/{metric_id} baseline is not beaten")
                        elif direction == "lower" and max(method_values) >= min(baseline_values):
                            baseline_failures.append(f"{comparison_id}/{metric_id} baseline is not beaten")
            uncertainty_id = str(claim.get("uncertainty_spec_id") or "")
            uncertainty_spec = uncertainty_specs.get(uncertainty_id) or {}
            uncertainty_entry = statistics_entries.get(uncertainty_id) or {}
            try:
                lower, upper = [float(item) for item in uncertainty_entry["interval"]]
                null = float(uncertainty_spec.get("null_value", 0.0))
                margin = float(uncertainty_spec.get("noninferiority_margin", 0.0))
                direction = str(uncertainty_spec.get("effect_direction") or "")
                rule = str(claim.get("minimum_effect_rule") or "")
                finite = all(math.isfinite(item) for item in (lower, upper, null, margin))
                if rule == "method_better_than_all_required_baselines":
                    uncertainty_passed = finite and (
                        lower > null if direction == "positive_is_better"
                        else upper < null if direction == "negative_is_better"
                        else False
                    )
                else:
                    uncertainty_passed = finite and margin >= 0 and (
                        lower >= null - margin if direction == "positive_is_better"
                        else upper <= null + margin if direction == "negative_is_better"
                        else False
                    )
            except (KeyError, TypeError, ValueError, IndexError):
                uncertainty_passed = False
            if not uncertainty_passed:
                baseline_failures.append(
                    f"{uncertainty_id or '<missing>'} interval does not satisfy the claim effect rule"
                )
        gates = {
            "current evidence": not evidence_blockers,
            "comparison receipts": not receipt_issues,
            "required baselines": not baseline_failures,
            "no contradictions": not contradictory,
        }
        if status == "supported" and not all(gates.values()):
            failed = [name for name, passed in gates.items() if not passed]
            findings.append(EvidenceFinding(
                "block", "claim_support_forbidden",
                f"claim {claim_id} cannot be supported; failed: {', '.join(failed)}. "
                + "; ".join(receipt_issues + baseline_failures)
                + ". Downgrade the claim or provide stronger evidence",
            ))
        elif receipt_issues:
            findings.append(EvidenceFinding(
                "block", "claim_receipts_invalid",
                f"claim {claim_id}: " + "; ".join(receipt_issues),
            ))
    return findings
