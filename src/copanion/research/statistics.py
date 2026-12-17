"""Validate design-matched, reproducible statistical receipts."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping

from .evidence import EvidenceFinding, _file_binding_issue


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_file(root: Path, value: Any) -> Path | None:
    path = Path(str(value or ""))
    if not str(path) or path.is_absolute() or ".." in path.parts:
        return None
    current = root.resolve()
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            return None
    resolved = (root / path).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        return None
    return resolved if resolved.is_file() else None


def validate_statistics_manifest(
    workspace: str | Path,
    contract: Mapping[str, Any],
    manifest_path: str | Path,
) -> list[EvidenceFinding]:
    specs = {
        str(item.get("uncertainty_spec_id")): item
        for item in (contract.get("uncertainty_specs") or [])
        if isinstance(item, Mapping) and item.get("uncertainty_spec_id")
    }
    required = {
        str(claim.get("uncertainty_spec_id"))
        for claim in (contract.get("claims") or [])
        if isinstance(claim, Mapping) and claim.get("uncertainty_spec_id")
    }
    if not specs and not required:
        return []
    root = Path(workspace).resolve()
    path = Path(manifest_path)
    if not path.is_file():
        return [EvidenceFinding(
            "block", "statistics_manifest_missing",
            f"headline uncertainty requires a statistics manifest: {path}",
        )]
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [EvidenceFinding("block", "statistics_manifest_invalid", f"statistics manifest is unreadable: {exc}")]
    findings: list[EvidenceFinding] = []
    entries = manifest.get("entries") if isinstance(manifest, Mapping) else None
    if manifest.get("schema_version") != 1 or not isinstance(entries, list):
        return [EvidenceFinding("block", "statistics_manifest_schema", "statistics manifest schema_version must be 1 with entries")]
    if manifest.get("_template") is True:
        findings.append(EvidenceFinding(
            "block", "statistics_template_unresolved",
            "statistics manifest is still a generated template",
        ))
    covered: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            findings.append(EvidenceFinding("block", "statistics_entry_invalid", f"statistics entry {index + 1} is not an object"))
            continue
        spec_id = str(entry.get("uncertainty_spec_id") or "")
        spec = specs.get(spec_id)
        if spec is None:
            findings.append(EvidenceFinding("block", "statistics_spec_unknown", f"statistics entry {index + 1} has unknown uncertainty spec"))
            continue
        covered.add(spec_id)
        cluster_unit = str(spec.get("cluster_unit") or "").strip()
        method = str(entry.get("method") or "").strip().lower()
        declared_method = str(spec.get("method") or "").strip().lower()
        if not declared_method or method != declared_method:
            findings.append(EvidenceFinding(
                "block", "statistics_method_mismatch",
                f"{spec_id} uses {method or '<missing>'}, contract requires {declared_method or '<missing>'}",
            ))
        if cluster_unit and method in {"row_bootstrap", "iid_bootstrap", "naive_bootstrap"}:
            findings.append(EvidenceFinding(
                "block", "statistics_dependence_mismatch",
                f"{spec_id} declares cluster_unit={cluster_unit} but uses {method}",
            ))
        if str(entry.get("independent_unit") or "") != str(spec.get("independent_unit") or ""):
            findings.append(EvidenceFinding("block", "statistics_unit_mismatch", f"{spec_id} independent unit differs from contract"))
        if str(entry.get("cluster_unit") or "") != cluster_unit:
            findings.append(EvidenceFinding("block", "statistics_cluster_mismatch", f"{spec_id} cluster unit differs from contract"))
        for field in ("metric_id", "comparison_id"):
            declared = str(spec.get(field) or "")
            if declared and str(entry.get(field) or "") != declared:
                findings.append(EvidenceFinding(
                    "block", "statistics_analysis_binding",
                    f"{spec_id} {field} differs from the contract",
                ))
        minimum_resamples = int(spec.get("minimum_resamples") or 1)
        if int(entry.get("resamples") or 0) < minimum_resamples:
            findings.append(EvidenceFinding("block", "statistics_resamples_insufficient", f"{spec_id} has too few resamples"))
        try:
            point_estimate = float(entry.get("point_estimate"))
            interval = entry.get("interval")
            lower = float(interval[0])
            upper = float(interval[1])
            confidence_level = float(entry.get("confidence_level"))
            declared_confidence = float(spec.get("confidence_level"))
            null_value = float(spec.get("null_value", 0.0))
            numerical_valid = (
                all(math.isfinite(value) for value in (
                    point_estimate, lower, upper, confidence_level,
                    declared_confidence, null_value,
                ))
                and lower <= point_estimate <= upper
                and 0.0 < confidence_level < 1.0
                and confidence_level == declared_confidence
            )
        except (TypeError, ValueError, OverflowError, IndexError):
            numerical_valid = False
        if not numerical_valid:
            findings.append(EvidenceFinding(
                "block", "statistics_interval_invalid",
                f"{spec_id} requires a finite ordered interval, point estimate, and matching confidence level",
            ))
        source = _safe_file(root, entry.get("source_artifact"))
        receipt = _safe_file(root, entry.get("execution_receipt"))
        if source is None or entry.get("source_sha256") != _sha256(source):
            findings.append(EvidenceFinding("block", "statistics_source_stale", f"{spec_id} source rows are missing or stale"))
        receipt_issue = _file_binding_issue(
            root,
            entry.get("execution_receipt"),
            entry.get("execution_receipt_sha256"),
            f"{spec_id} statistics receipt",
        )
        code_issue = _file_binding_issue(
            root,
            entry.get("code_path"),
            entry.get("code_sha256"),
            f"{spec_id} statistics code",
        )
        if code_issue:
            findings.append(EvidenceFinding(
                "block", "statistics_code_stale", code_issue,
            ))
        if receipt is None or receipt_issue:
            findings.append(EvidenceFinding("block", "statistics_receipt_missing", f"{spec_id} has no execution receipt"))
        else:
            try:
                reproduced = json.loads(receipt.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                reproduced = {}
            if (
                reproduced.get("status") != "passed"
                or reproduced.get("source_sha256") != entry.get("source_sha256")
                or reproduced.get("code_sha256") != entry.get("code_sha256")
                or str(reproduced.get("method") or "").lower() != method
                or reproduced.get("seed") != entry.get("seed")
                or reproduced.get("resamples") != entry.get("resamples")
            ):
                findings.append(EvidenceFinding(
                    "block", "statistics_receipt_binding",
                    f"{spec_id} execution receipt is not bound to the current method/code/source/seed",
                ))
            for field in ("point_estimate", "interval"):
                if reproduced.get(field) != entry.get(field):
                    findings.append(EvidenceFinding(
                        "block", "statistics_not_reproduced", f"{spec_id} {field} differs from its execution receipt",
                    ))
            for field in ("confidence_level", "null_value"):
                if reproduced.get(field) != entry.get(field):
                    findings.append(EvidenceFinding(
                        "block", "statistics_not_reproduced",
                        f"{spec_id} {field} differs from its execution receipt",
                    ))
    missing = sorted(required - covered)
    if missing:
        findings.append(EvidenceFinding(
            "block", "statistics_claim_coverage", f"claims lack uncertainty receipts for: {', '.join(missing)}",
        ))
    return findings