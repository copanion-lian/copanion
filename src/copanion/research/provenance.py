"""Immutable transformation, parser, and evaluator provenance checks."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Mapping

from .evidence import EvidenceFinding, _file_binding_issue
from .locking import locked_file


POSITIONAL_PARSERS = {"positional", "first_numbers", "unlabeled_numbers", "regex_numbers"}


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"non-object row in {path.name}")
            rows.append(value)
    return rows


def commit_transform(cache_dir: str | Path, key: str, record: Mapping[str, Any]) -> Path:
    """Atomically commit one immutable transform; conflicting writers fail."""
    root = Path(cache_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    key_digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    target = root / f"{key_digest}.json"
    lock = root / ".lock"
    payload = json.dumps(dict(record), sort_keys=True, ensure_ascii=True, indent=2) + "\n"
    with locked_file(lock):
        if target.is_file():
            current = target.read_text(encoding="utf-8")
            if current != payload:
                raise ValueError(f"conflicting immutable transform for key {key}")
            return target
        fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return target


def validate_provenance_manifests(
    workspace: str | Path,
    contract: Mapping[str, Any],
    *,
    transformation_manifest: str | Path,
    parser_manifest: str | Path,
    evaluator_manifest: str | Path,
) -> list[EvidenceFinding]:
    root = Path(workspace).resolve()
    findings: list[EvidenceFinding] = []
    try:
        transforms = _jsonl(Path(transformation_manifest))
        parsers = _jsonl(Path(parser_manifest))
        evaluators = _jsonl(Path(evaluator_manifest))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return [EvidenceFinding("block", "provenance_manifest_invalid", f"provenance manifest is unreadable: {exc}")]

    transform_specs = contract.get("transformation_specs") or []
    if transform_specs and not transforms:
        findings.append(EvidenceFinding("block", "transformation_manifest_missing", "declared transformations have no immutable manifest"))
    by_key: dict[str, str] = {}
    required_transform_specs = {
        str(item.get("transformation_spec_id"))
        for item in transform_specs
        if isinstance(item, Mapping) and item.get("transformation_spec_id")
    }
    covered_transform_specs: set[str] = set()
    for row in transforms:
        transform_spec_id = str(row.get("transformation_spec_id") or "")
        if transform_spec_id not in required_transform_specs:
            findings.append(EvidenceFinding(
                "block", "transform_spec_unknown",
                f"transform row has unknown transformation_spec_id={transform_spec_id or '<missing>'}",
            ))
        key = str(row.get("transform_key") or row.get("transform_id") or "")
        output_hash = str(row.get("output_sha256") or "")
        if key in by_key and by_key[key] != output_hash:
            findings.append(EvidenceFinding("block", "transform_conflict", f"transform key {key} resolves to conflicting output hashes"))
        by_key[key] = output_hash
        source_issue = _file_binding_issue(
            root, row.get("source_path"), row.get("source_sha256"),
            f"transform {key} source",
        )
        output_issue = _file_binding_issue(
            root, row.get("output_path"), row.get("output_sha256"),
            f"transform {key} output",
        )
        if source_issue or output_issue:
            findings.append(EvidenceFinding(
                "block", "transform_artifact_stale",
                f"transform {key}: {source_issue or output_issue}",
            ))
        status = str(row.get("status") or "").lower()
        if status not in {"valid", "invalid", "fallback"}:
            findings.append(EvidenceFinding(
                "block", "transform_status_invalid",
                f"transform {key} has unknown status={status or '<missing>'}",
            ))
        if status == "valid" and transform_spec_id in required_transform_specs:
            covered_transform_specs.add(transform_spec_id)
        if (status == "fallback" and row.get("canonical_eligible") is not False) or (
            status == "valid" and row.get("source_sha256") == row.get("output_sha256")
        ):
            findings.append(EvidenceFinding("block", "transform_silent_fallback", f"transform {key} silently reuses its source"))
        if status == "valid":
            language = row.get("language_check") or {}
            semantic = row.get("semantic_check") or {}
            if language.get("expected") and language.get("observed") != language.get("expected"):
                findings.append(EvidenceFinding("block", "transform_language_invalid", f"transform {key} failed target-language validation"))
            if semantic.get("passed") is not True or row.get("answer_space_preserved") is not True:
                findings.append(EvidenceFinding("block", "transform_semantics_invalid", f"transform {key} failed semantic/answer-space validation"))
    missing_transform_specs = required_transform_specs - covered_transform_specs
    if missing_transform_specs:
        findings.append(EvidenceFinding(
            "block", "transformation_coverage_missing",
            "transformation manifest lacks spec(s): " + ", ".join(sorted(missing_transform_specs)),
        ))

    parser_specs = {
        str(item.get("cell_id")): item
        for item in (contract.get("parser_specs") or [])
        if isinstance(item, Mapping) and item.get("cell_id")
    }
    parser_totals: dict[str, list[int]] = {}
    for row in parsers:
        cell_id = str(row.get("cell_id") or "")
        if row.get("_template") is True:
            findings.append(EvidenceFinding(
                "block", "parser_template_unresolved",
                f"parser row for cell {cell_id or '?'} is still a generated template",
            ))
        if cell_id not in parser_specs:
            findings.append(EvidenceFinding(
                "block", "parser_spec_unknown",
                f"parser row has unknown cell_id={cell_id or '<missing>'}",
            ))
        strategy = str(row.get("strategy") or "").lower()
        if strategy in POSITIONAL_PARSERS and row.get("headline_eligible") is not False:
            findings.append(EvidenceFinding("block", "parser_positional_invalid", f"cell {cell_id} uses positional unlabeled-number parsing"))
        total, fallback = parser_totals.setdefault(cell_id, [0, 0])
        parser_totals[cell_id] = [total + 1, fallback + int(row.get("fallback") is True)]
    for cell_id, spec in parser_specs.items():
        total, fallback = parser_totals.get(cell_id, [0, 0])
        threshold = float(spec.get("maximum_fallback_rate") or 0.0)
        rate = fallback / total if total else 1.0
        if total == 0:
            findings.append(EvidenceFinding(
                "block", "parser_coverage_missing",
                f"cell {cell_id} has no parser observations",
            ))
        elif rate > threshold:
            findings.append(EvidenceFinding("block", "parser_fallback_exceeded", f"cell {cell_id} parser fallback rate {rate:.3f} exceeds {threshold:.3f}"))

    evaluator_specs = contract.get("evaluator_specs") or []
    if evaluator_specs and not evaluators:
        findings.append(EvidenceFinding("block", "evaluator_manifest_missing", "declared evaluator audits have no manifest"))
    for spec in evaluator_specs:
        if not isinstance(spec, Mapping):
            continue
        spec_id = str(spec.get("evaluator_spec_id") or "?")
        matched = [row for row in evaluators if row.get("evaluator_spec_id") == spec_id]
        for row in matched:
            primary_issue = _file_binding_issue(
                root,
                row.get("primary_target_response_path"),
                row.get("primary_target_response_sha256"),
                f"{spec_id} primary target response",
            )
            audit_issue = _file_binding_issue(
                root,
                row.get("audit_target_response_path"),
                row.get("audit_target_response_sha256"),
                f"{spec_id} audit target response",
            )
            if primary_issue or audit_issue:
                findings.append(EvidenceFinding(
                    "block", "evaluator_target_artifact_stale",
                    f"{spec_id}: {primary_issue or audit_issue}",
                ))
        bad_hashes = [row for row in matched if row.get("primary_target_response_sha256") != row.get("audit_target_response_sha256")]
        if bad_hashes:
            findings.append(EvidenceFinding("block", "evaluator_target_regenerated", f"{spec_id} compares judges on different target-response bytes"))
        unique_units = {str(row.get("source_item_id") or "") for row in matched} - {""}
        minimum = int(spec.get("minimum_unique_units") or 1)
        if len(unique_units) < minimum:
            findings.append(EvidenceFinding("block", "evaluator_coverage_insufficient", f"{spec_id} has {len(unique_units)}/{minimum} unique audit units"))
        required_controls = {str(item) for item in (spec.get("required_controls") or [])}
        controls = {str(row.get("control_id") or "") for row in matched}
        missing_controls = required_controls - controls
        if missing_controls:
            findings.append(EvidenceFinding("block", "evaluator_controls_missing", f"{spec_id} lacks controls: {sorted(missing_controls)}"))
    declared_evaluators = {
        str(item.get("evaluator_spec_id"))
        for item in evaluator_specs
        if isinstance(item, Mapping) and item.get("evaluator_spec_id")
    }
    unknown_evaluators = {
        str(row.get("evaluator_spec_id") or "") for row in evaluators
    } - declared_evaluators
    if unknown_evaluators:
        findings.append(EvidenceFinding(
            "block", "evaluator_spec_unknown",
            "evaluator manifest has unknown spec(s): " + ", ".join(sorted(unknown_evaluators)),
        ))
    return findings