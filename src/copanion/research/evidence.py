"""Generic experiment-contract and execution-evidence validation.

The validator deliberately reasons about claims, comparisons, cells, units,
metrics, and receipts rather than any research domain.  Missing legacy proof is
reported as unverified; it is never synthesized from prose.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional


CLAIM_BEARING_MODES = {"end_to_end"}
EVIDENCE_MODES = CLAIM_BEARING_MODES | {"response_only", "simulation"}
VERIFIER_TYPES = {
    "test_command",
    "schema_check",
    "artifact_comparison",
    "state_query",
    "human_rubric",
    "blinded_model_rubric",
}
LEXICAL_VERIFIER_TYPES = {"lexical", "substring", "keyword", "response_length"}
TASK_FAILURE_CATEGORIES = {
    "incorrect_answer",
    "incorrect_output",
    "task_failure",
    "wrong_answer",
}


@dataclass(frozen=True)
class EvidenceFinding:
    severity: str
    code: str
    message: str


@dataclass(frozen=True)
class EvidenceBundlePaths:
    """Caller-resolved files that make up one experiment evidence bundle."""

    workspace_root: Path
    contract: Path
    execution_manifest: Path
    results: tuple[Path, ...]
    statistics_manifest: Path
    transformation_manifest: Path
    parser_manifest: Path
    evaluator_manifest: Path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_sha256(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return len(text) == 64 and all(character in "0123456789abcdef" for character in text)


def _load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _load_jsonl(paths: Iterable[Path]) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for path in paths:
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError as exc:
                    errors.append(f"{path.name}:{line_number}: {exc.msg}")
                    continue
                if not isinstance(value, dict):
                    errors.append(f"{path.name}:{line_number}: row is not an object")
                    continue
                rows.append(value)
    return rows, errors


def _raw_case_failure_issue(path: Path) -> Optional[str]:
    try:
        rows, errors = _load_jsonl((path,))
    except OSError as exc:
        return f"raw output {path.name} is unreadable: {exc}"
    if errors:
        return f"raw output {path.name} has invalid JSONL rows: {errors[0]}"
    for index, row in enumerate(rows, 1):
        details = row.get("validator_details")
        details = details if isinstance(details, Mapping) else {}
        status = str(row.get("status") or "").strip().lower()
        category = str(
            row.get("failure_category")
            or row.get("error_category")
            or details.get("failure_category")
            or details.get("error_category")
            or ""
        ).strip().lower().replace("-", "_").replace(" ", "_")
        failed = (
            bool(category)
            or
            any(
                key in row and row.get(key) is False
                for key in ("task_success", "success", "passed")
            )
            or status in {
                "crash", "dependency_error", "error", "failed", "incomplete",
                "infra_error", "parser_failure", "setup_error", "timeout",
            }
            or (
                isinstance(details.get("returncode"), int)
                and details.get("returncode") != 0
            )
        )
        if not failed:
            continue
        if not category:
            return (
                f"raw output {path.name} row {index} failed without an explicit "
                "failure_category distinguishing task failure from infrastructure failure"
            )
        if category not in TASK_FAILURE_CATEGORIES:
            return (
                f"raw output {path.name} row {index} has unresolved "
                f"non-task failure_category={category}"
            )
    return None


def _ids(values: Any, key: str) -> set[str]:
    if not isinstance(values, list):
        return set()
    return {
        str(value.get(key) or "").strip()
        for value in values
        if isinstance(value, Mapping) and str(value.get(key) or "").strip()
    }


def _as_string_set(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value} if value else set()
    if not isinstance(value, list):
        return set()
    return {str(item).strip() for item in value if str(item).strip()}


def _contract_shape_findings(contract: Mapping[str, Any]) -> list[EvidenceFinding]:
    findings: list[EvidenceFinding] = []
    if contract.get("template") is True:
        findings.append(EvidenceFinding(
            "block", "contract_template_unresolved",
            "experiment contract is still the canonical template; customize it and remove template=true",
        ))
    if contract.get("schema_version") != 1:
        findings.append(EvidenceFinding(
            "block", "contract_schema", "experiment contract schema_version must be 1",
        ))
    for field, key, required in (
        ("claims", "claim_id", True),
        ("comparisons", "comparison_id", True),
        ("metrics", "metric_id", True),
        ("cells", "cell_id", True),
        ("baselines", "baseline_id", True),
        ("sampling_specs", "sampling_spec_id", True),
        ("uncertainty_specs", "uncertainty_spec_id", True),
        ("evaluator_specs", "evaluator_spec_id", False),
        ("transformation_specs", "transformation_spec_id", False),
    ):
        entries = contract.get(field)
        identifiers = _ids(entries, key)
        if not isinstance(entries, list):
            findings.append(EvidenceFinding(
                "block", f"contract_{field}_missing", f"experiment contract requires {field} as an array",
            ))
        elif required and not entries:
            findings.append(EvidenceFinding(
                "block", f"contract_{field}_missing", f"experiment contract requires non-empty {field}",
            ))
        elif len(identifiers) != len(entries):
            findings.append(EvidenceFinding(
                "block", f"contract_{field}_ids", f"experiment contract {field} require unique non-empty {key} values",
            ))
    claim_ids = _ids(contract.get("claims"), "claim_id")
    for claim in contract.get("claims") or []:
        if not isinstance(claim, Mapping):
            continue
        digest = str(claim.get("claim_text_sha256") or "")
        if not _is_sha256(digest):
            findings.append(EvidenceFinding(
                "block", "claim_text_hash_invalid",
                f"claim {claim.get('claim_id') or '?'} requires a lowercase SHA-256 claim_text_sha256",
            ))
    if len(claim_ids) != len(contract.get("claims") or []):
        return findings
    return findings


def validate_contract_document(contract: Mapping[str, Any]) -> list[EvidenceFinding]:
    """Validate an experiment-contract document without resolving workspace paths."""
    if not isinstance(contract, Mapping):
        return [EvidenceFinding("block", "contract_invalid", "experiment contract must be a JSON object")]
    findings = _contract_shape_findings(contract)
    claims = {
        str(item.get("claim_id")): item
        for item in (contract.get("claims") or [])
        if isinstance(item, Mapping) and item.get("claim_id")
    }
    comparisons = _ids(contract.get("comparisons"), "comparison_id")
    metrics = _ids(contract.get("metrics"), "metric_id")
    metric_specs = {
        str(item.get("metric_id")): item
        for item in (contract.get("metrics") or [])
        if isinstance(item, Mapping) and item.get("metric_id")
    }
    cells = _ids(contract.get("cells"), "cell_id")
    baselines = _ids(contract.get("baselines"), "baseline_id")
    uncertainty = _ids(contract.get("uncertainty_specs"), "uncertainty_spec_id")
    sampling = _ids(contract.get("sampling_specs"), "sampling_spec_id")
    uncertainty_by_id = {
        str(item.get("uncertainty_spec_id")): item
        for item in (contract.get("uncertainty_specs") or [])
        if isinstance(item, Mapping) and item.get("uncertainty_spec_id")
    }
    for field in ("parser_specs", "tuning_parameters"):
        if field not in contract or not isinstance(contract.get(field), list):
            findings.append(EvidenceFinding(
                "block", f"contract_{field}_type",
                f"experiment contract {field} must be a list",
            ))
    for metric in contract.get("metrics") or []:
        if not isinstance(metric, Mapping):
            continue
        metric_id = str(metric.get("metric_id") or "?")
        if str(metric.get("direction") or "").lower() not in {"higher", "lower"}:
            findings.append(EvidenceFinding(
                "block", "metric_direction_invalid",
                f"metric {metric_id} direction must be higher or lower",
            ))
        bounds = metric.get("range")
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in bounds)
            or float(bounds[0]) > float(bounds[1])
        ):
            findings.append(EvidenceFinding(
                "block", "metric_range_invalid",
                f"metric {metric_id} range must be [minimum, maximum]",
            ))
    if not cells or not baselines:
        findings.append(EvidenceFinding(
            "block", "contract_methods_missing",
            "empirical contract requires at least one method cell and one explicit baseline",
        ))
    for claim_id, claim in claims.items():
        claim_comparisons = _as_string_set(claim.get("comparison_ids"))
        claim_baselines = _as_string_set(claim.get("required_baseline_ids"))
        claim_metrics = _as_string_set(claim.get("required_metric_ids"))
        missing_comparisons = claim_comparisons - comparisons
        missing_baselines = claim_baselines - baselines
        missing_metrics = claim_metrics - metrics
        uncertainty_id = str(claim.get("uncertainty_spec_id") or "")
        uncertainty_spec = uncertainty_by_id.get(uncertainty_id) or {}
        uncertainty_binding_invalid = bool(uncertainty_spec) and (
            str(uncertainty_spec.get("comparison_id") or "") not in claim_comparisons
            or str(uncertainty_spec.get("metric_id") or "") not in claim_metrics
        )
        effect_rule = str(claim.get("minimum_effect_rule") or "")
        if effect_rule not in {
            "method_better_than_all_required_baselines",
            "method_not_worse_than_required_baselines",
        }:
            findings.append(EvidenceFinding(
                "block", "claim_effect_rule_invalid",
                f"claim {claim_id} has unsupported minimum_effect_rule={effect_rule or '<missing>'}",
            ))
        if (
            not claim_comparisons
            or not claim_baselines
            or not claim_metrics
            or missing_comparisons
            or missing_baselines
            or missing_metrics
            or not uncertainty_id
            or uncertainty_id not in uncertainty
            or uncertainty_binding_invalid
        ):
            findings.append(EvidenceFinding(
                "block", "claim_contract_unresolved",
                f"claim {claim_id} has unresolved comparisons={sorted(missing_comparisons)}, "
                f"baselines={sorted(missing_baselines)}, metrics={sorted(missing_metrics)}, "
                f"uncertainty={uncertainty_id or '<missing>'}",
            ))
    for comparison in contract.get("comparisons") or []:
        if not isinstance(comparison, Mapping):
            continue
        comparison_id = str(comparison.get("comparison_id") or "?")
        missing_cells = _as_string_set(comparison.get("required_cells")) - cells
        missing_controls = _as_string_set(comparison.get("required_controls")) - baselines
        required_cells = _as_string_set(comparison.get("required_cells"))
        required_controls = _as_string_set(comparison.get("required_controls"))
        sampling_spec_id = str(comparison.get("sampling_spec_id") or "")
        if (
            not required_cells
            or not required_controls
            or missing_cells
            or missing_controls
            or sampling_spec_id not in sampling
        ):
            findings.append(EvidenceFinding(
                "block", "comparison_contract_unresolved",
                f"comparison {comparison_id} has cells={sorted(required_cells)} unknown_cells={sorted(missing_cells)} "
                f"controls={sorted(required_controls)} unknown_controls={sorted(missing_controls)} "
                f"sampling_spec={sampling_spec_id or '<missing>'}",
            ))
        if not isinstance(comparison.get("paired"), bool):
            findings.append(EvidenceFinding(
                "block", "comparison_pairing_invalid",
                f"comparison {comparison_id} requires paired=true|false",
            ))
        if not str(comparison.get("independent_unit") or "").strip():
            findings.append(EvidenceFinding(
                "block", "comparison_unit_missing", f"comparison {comparison_id} lacks independent_unit",
            ))
        try:
            repetitions = int(comparison.get("required_repetitions") or 0)
        except (TypeError, ValueError):
            repetitions = 0
        if repetitions <= 0:
            findings.append(EvidenceFinding(
                "block", "comparison_repetitions_invalid",
                f"comparison {comparison_id} requires a positive required_repetitions value",
            ))
    for spec in contract.get("sampling_specs") or []:
        if not isinstance(spec, Mapping):
            continue
        if not str(spec.get("manifest") or "").strip():
            findings.append(EvidenceFinding(
                "block", "sampling_manifest_path_missing",
                f"sampling spec {spec.get('sampling_spec_id') or '?'} lacks manifest",
            ))
    for spec_id, spec in uncertainty_by_id.items():
        try:
            confidence = float(spec.get("confidence_level"))
            minimum_resamples = int(spec.get("minimum_resamples"))
            null_value = float(spec.get("null_value", 0.0))
            valid = (
                math.isfinite(confidence)
                and 0.0 < confidence < 1.0
                and minimum_resamples > 0
                and math.isfinite(null_value)
                and bool(str(spec.get("method") or "").strip())
                and str(spec.get("effect_direction") or "") in {
                    "positive_is_better", "negative_is_better"
                }
            )
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            findings.append(EvidenceFinding(
                "block", "uncertainty_spec_invalid",
                f"uncertainty spec {spec_id} requires method, positive resamples, confidence_level, and finite null_value",
            ))
    return findings


def validate_contract_file(path: str | Path) -> list[EvidenceFinding]:
    """Load and validate an experiment contract from a caller-supplied path."""
    contract_path = Path(path)
    if not contract_path.is_file():
        return [EvidenceFinding(
            "block", "experiment_contract_missing",
            f"experiment contract is missing: {contract_path}",
        )]
    try:
        contract = _load_json(contract_path)
    except (OSError, json.JSONDecodeError) as exc:
        return [EvidenceFinding(
            "block", "contract_invalid",
            f"experiment contract is unreadable: {exc}",
        )]
    if not isinstance(contract, Mapping):
        return [EvidenceFinding(
            "block", "contract_invalid",
            "experiment contract must be a JSON object",
        )]
    return validate_contract_document(contract)


def _receipt_path(workspace: Path, raw_path: Any) -> Optional[Path]:
    value = str(raw_path or "").strip()
    if not value:
        return None
    candidate = Path(value)
    path = candidate if candidate.is_absolute() else workspace / candidate
    try:
        relative = path.absolute().relative_to(workspace.resolve())
        current = workspace.resolve()
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return None
        resolved = path.resolve()
        resolved.relative_to(workspace.resolve())
    except (OSError, ValueError):
        return None
    return resolved


def _file_binding_issue(
    workspace: Path,
    raw_path: Any,
    expected_sha256: Any,
    label: str,
    cache: Optional[dict[tuple[str, str, str], Optional[str]]] = None,
) -> Optional[str]:
    cache_key = (
        str(raw_path or "").strip(),
        str(expected_sha256 or "").strip().lower(),
        label,
    )
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    path = _receipt_path(workspace, raw_path)
    if path is None or not path.is_file() or path.is_symlink():
        issue = f"{label} is missing, unsafe, or outside the workspace"
    elif not _is_sha256(cache_key[1]):
        issue = f"{label} has an invalid SHA-256 binding"
    elif _sha256(path) != cache_key[1]:
        issue = f"{label} SHA-256 does not match the current file"
    else:
        issue = None
    if cache is not None:
        cache[cache_key] = issue
    return issue


def _explicit_path_issue(
    safety_root: Path,
    path: Path,
    label: str,
    *,
    required: bool = False,
) -> Optional[str]:
    """Validate one caller-supplied path without following symlinks."""
    root = safety_root.resolve()
    try:
        relative = path.absolute().relative_to(root)
        current = root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return f"{label} contains a symlink"
        current.resolve(strict=False).relative_to(root)
    except (OSError, ValueError):
        return f"{label} is outside the safety root"
    if required and not current.is_file():
        return f"{label} is missing"
    if current.exists() and not current.is_file():
        return f"{label} is not a regular file"
    return None


def _validate_verifier_receipt(
    workspace: Path,
    raw_path: Any,
    *,
    expected_final_hash: str,
) -> Optional[str]:
    path = _receipt_path(workspace, raw_path)
    if path is None or not path.is_file():
        return "missing verifier receipt"
    try:
        receipt = _load_json(path)
    except (OSError, json.JSONDecodeError):
        return f"unreadable verifier receipt {path.name}"
    verifier_type = str(receipt.get("verifier_type") or "").strip().lower()
    if verifier_type in LEXICAL_VERIFIER_TYPES or verifier_type not in VERIFIER_TYPES:
        return f"invalid verifier_type={verifier_type or '<missing>'}"
    if not str(receipt.get("input_sha256") or "").strip():
        return "verifier receipt lacks input_sha256"
    if not str(receipt.get("raw_output_path") or "").strip() or not str(
        receipt.get("raw_output_sha256") or ""
    ).strip():
        return "verifier receipt lacks raw output path/hash"
    requirements = receipt.get("mandatory_requirements_checked")
    if (
        not isinstance(requirements, list)
        or not requirements
        or any(not isinstance(item, str) or not item.strip() for item in requirements)
    ):
        return "verifier receipt lacks mandatory_requirements_checked"
    input_issue = _file_binding_issue(
        workspace,
        receipt.get("input_path"),
        receipt.get("input_sha256"),
        "verifier input",
    )
    if input_issue:
        return input_issue
    output_issue = _file_binding_issue(
        workspace,
        receipt.get("raw_output_path"),
        receipt.get("raw_output_sha256"),
        "verifier raw output",
    )
    if output_issue:
        return output_issue
    status = str(receipt.get("status") or receipt.get("verdict") or "").strip().lower()
    exit_code = receipt.get("exit_code")
    if status not in {"passed", "pass", "accepted"} and exit_code != 0:
        return "verifier receipt does not record a successful verdict or exit code"
    verifier_final = str(receipt.get("final_state_sha256") or "").strip()
    if expected_final_hash and verifier_final != expected_final_hash:
        return "verifier and execution receipts bind different final states"
    return None


def _validate_v2_data_access(execution: Mapping[str, Any]) -> str | None:
    """Validate the minimal schema-v2 data-access declaration."""
    data_access = execution.get("data_access")
    if not isinstance(data_access, Mapping):
        return "schema-v2 end_to_end execution receipt requires data_access"
    fields = (
        "prediction_input_fields",
        "evaluation_only_fields",
        "evaluation_fields_accessed_during_prediction",
    )
    for field in fields:
        values = data_access.get(field)
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not value.strip()
            for value in values
        ):
            return f"data_access.{field} must be an array of non-empty strings"
    accessed = data_access["evaluation_fields_accessed_during_prediction"]
    if accessed:
        return (
            "prediction accessed evaluation-only fields: "
            + ", ".join(sorted(set(accessed)))
        )
    return None


def _validate_execution_manifest(
    workspace: Path,
    contract_sha256: str,
    manifest_path: Path,
) -> tuple[list[EvidenceFinding], dict[tuple[str, str], dict[str, Any]]]:
    if not manifest_path.is_file():
        return [EvidenceFinding(
            "block", "execution_manifest_missing",
            f"claim-bearing experiment requires an execution manifest: {manifest_path}",
        )], {}
    try:
        manifest = _load_json(manifest_path)
    except (OSError, json.JSONDecodeError) as exc:
        return [EvidenceFinding(
            "block", "execution_manifest_invalid", f"execution manifest is unreadable: {exc}",
        )], {}
    findings: list[EvidenceFinding] = []
    if manifest.get("_template") is True:
        findings.append(EvidenceFinding(
            "block", "execution_template_unresolved",
            "execution manifest is still a generated template",
        ))
    schema_version = manifest.get("schema_version")
    if schema_version not in {1, 2}:
        findings.append(EvidenceFinding(
            "block", "execution_manifest_schema",
            "execution manifest schema_version must be 1 or 2",
        ))
    manifest_contract = str(manifest.get("contract_sha256") or "").strip()
    if manifest_contract != contract_sha256:
        findings.append(EvidenceFinding(
            "block", "execution_contract_stale", "execution manifest is not bound to the current experiment contract",
        ))
    default_mode = str(manifest.get("evidence_mode") or "").strip().lower()
    if default_mode not in EVIDENCE_MODES:
        findings.append(EvidenceFinding(
            "block", "evidence_mode_invalid", "execution manifest requires an explicit valid evidence_mode",
        ))
    units = manifest.get("task_units")
    if not isinstance(units, list) or not units:
        findings.append(EvidenceFinding(
            "block", "task_units_missing", "execution manifest requires non-empty task_units",
        ))
        return findings, {}
    indexed: dict[tuple[str, str], dict[str, Any]] = {}
    binding_cache: dict[tuple[str, str, str], Optional[str]] = {}
    for index, unit in enumerate(units):
        if not isinstance(unit, dict):
            findings.append(EvidenceFinding(
                "block", "task_unit_invalid", f"task_units[{index}] is not an object",
            ))
            continue
        if unit.get("_template") is True:
            findings.append(EvidenceFinding(
                "block", "task_unit_template_unresolved",
                f"task_units[{index}] is still a generated template",
            ))
        task_id = str(unit.get("task_instance_id") or "").strip()
        cell_id = str(
            unit.get("cell_id")
            or unit.get("baseline_id")
            or unit.get("condition")
            or ""
        ).strip()
        mode = str(unit.get("evidence_mode") or default_mode).strip().lower()
        required_hashes = (
            "task_spec_sha256", "initial_state_sha256", "condition_config_sha256",
        )
        missing = [key for key in required_hashes if not str(unit.get(key) or "").strip()]
        if not task_id or not cell_id or missing:
            findings.append(EvidenceFinding(
                "block", "task_unit_binding_missing",
                f"task_units[{index}] lacks task/cell identity or hashes: {', '.join(missing)}",
            ))
            continue
        if mode not in EVIDENCE_MODES:
            findings.append(EvidenceFinding(
                "block", "task_unit_evidence_mode", f"task unit {task_id}/{cell_id} has invalid evidence_mode",
            ))
            continue
        for path_key, hash_key, label in (
            ("task_spec_path", "task_spec_sha256", "task specification"),
            ("initial_state_artifact", "initial_state_sha256", "initial state"),
            ("condition_config_path", "condition_config_sha256", "condition configuration"),
        ):
            issue = _file_binding_issue(
                workspace,
                unit.get(path_key),
                unit.get(hash_key),
                label,
                binding_cache,
            )
            if issue:
                findings.append(EvidenceFinding(
                    "block", "task_unit_artifact_binding",
                    f"{task_id}/{cell_id}: {issue}",
                ))
                continue
        if mode == "end_to_end":
            execution_path = _receipt_path(workspace, unit.get("execution_receipt"))
            if execution_path is None or not execution_path.is_file():
                findings.append(EvidenceFinding(
                    "block", "execution_receipt_missing", f"end_to_end unit {task_id}/{cell_id} lacks an execution receipt",
                ))
                continue
            try:
                execution = _load_json(execution_path)
            except (OSError, json.JSONDecodeError):
                findings.append(EvidenceFinding(
                    "block", "execution_receipt_invalid", f"execution receipt for {task_id}/{cell_id} is unreadable",
                ))
                continue
            if schema_version == 2:
                data_access_issue = _validate_v2_data_access(execution)
                if data_access_issue:
                    findings.append(EvidenceFinding(
                        "block", "execution_data_access_invalid",
                        f"execution receipt for {task_id}/{cell_id}: {data_access_issue}",
                    ))
                    continue
            required_execution = (
                "initial_state_sha256", "task_spec_sha256", "condition_config_sha256",
                "final_state_sha256", "started_at", "ended_at", "terminal_state",
            )
            absent = [key for key in required_execution if not str(execution.get(key) or "").strip()]
            mismatched = [
                key for key in required_hashes
                if str(execution.get(key) or "") != str(unit.get(key) or "")
            ]
            if absent or mismatched:
                findings.append(EvidenceFinding(
                    "block", "execution_receipt_binding",
                    f"execution receipt for {task_id}/{cell_id} lacks or mismatches: "
                    + ", ".join(absent + mismatched),
                ))
                continue
            final_issue = _file_binding_issue(
                workspace,
                execution.get("final_state_artifact"),
                execution.get("final_state_sha256"),
                "final state",
            )
            if final_issue:
                findings.append(EvidenceFinding(
                    "block", "execution_receipt_binding",
                    f"execution receipt for {task_id}/{cell_id}: {final_issue}",
                ))
                continue
            if str(execution.get("terminal_state") or "").lower() not in {
                "completed", "passed", "success"
            }:
                findings.append(EvidenceFinding(
                    "block", "execution_terminal_state",
                    f"execution receipt for {task_id}/{cell_id} is not successful",
                ))
                continue
            verifier_issue = _validate_verifier_receipt(
                workspace,
                unit.get("verifier_receipt"),
                expected_final_hash=str(execution.get("final_state_sha256") or ""),
            )
            if verifier_issue:
                findings.append(EvidenceFinding(
                    "block", "verifier_receipt_invalid", f"{task_id}/{cell_id}: {verifier_issue}",
                ))
                continue
        indexed[(task_id, cell_id)] = {**unit, "evidence_mode": mode}
    return findings, indexed


def _coverage_findings(
    workspace: Path,
    contract: Mapping[str, Any],
    contract_sha256: str,
    rows: list[dict[str, Any]],
    units: Mapping[tuple[str, str], dict[str, Any]],
) -> list[EvidenceFinding]:
    findings: list[EvidenceFinding] = []
    claims = _ids(contract.get("claims"), "claim_id")
    claim_specs = {
        str(item.get("claim_id")): item
        for item in (contract.get("claims") or [])
        if isinstance(item, Mapping) and item.get("claim_id")
    }
    metrics = _ids(contract.get("metrics"), "metric_id")
    metric_specs = {
        str(item.get("metric_id")): item
        for item in (contract.get("metrics") or [])
        if isinstance(item, Mapping) and item.get("metric_id")
    }
    cells = _ids(contract.get("cells"), "cell_id")
    baselines = _ids(contract.get("baselines"), "baseline_id")
    comparisons = {
        str(item.get("comparison_id")): item
        for item in (contract.get("comparisons") or [])
        if isinstance(item, Mapping) and item.get("comparison_id")
    }
    present_cells: set[str] = set()
    present_baselines: set[str] = set()
    present_metrics: set[str] = set()
    present_claims: set[str] = set()
    comparison_units: dict[tuple[str, str], set[str]] = {}
    comparison_repetitions: dict[tuple[str, str], set[int]] = {}
    failures: list[str] = []
    checked_raw_outputs: set[Path] = set()
    binding_cache: dict[tuple[str, str, str], Optional[str]] = {}
    for index, row in enumerate(rows):
        if row.get("_template") is True:
            findings.append(EvidenceFinding(
                "block", "result_template_unresolved",
                f"result row {index + 1} is still a generated template",
            ))
        if str(row.get("contract_sha256") or "") != contract_sha256:
            findings.append(EvidenceFinding(
                "block", "row_contract_stale", f"result row {index + 1} is not bound to the current contract",
            ))
        row_claims = _as_string_set(row.get("claim_ids"))
        unknown_claims = row_claims - claims
        if not row_claims or unknown_claims:
            findings.append(EvidenceFinding(
                "block", "row_claim_mapping", f"result row {index + 1} has missing/unknown claim_ids: {sorted(unknown_claims)}",
            ))
        comparison_id = str(row.get("comparison_id") or "").strip()
        if comparison_id not in comparisons:
            findings.append(EvidenceFinding(
                "block", "row_comparison_mapping", f"result row {index + 1} has unknown comparison_id={comparison_id or '<missing>'}",
            ))
        cell_id = str(row.get("cell_id") or "").strip()
        baseline_id = str(row.get("baseline_id") or "").strip()
        if bool(cell_id) == bool(baseline_id):
            findings.append(EvidenceFinding(
                "block", "row_method_role", f"result row {index + 1} must identify exactly one cell_id or baseline_id",
            ))
        comparison = comparisons.get(comparison_id) or {}
        if cell_id and cell_id not in _as_string_set(comparison.get("required_cells")):
            findings.append(EvidenceFinding(
                "block", "row_method_role",
                f"result row {index + 1} cell_id={cell_id} is not required by comparison {comparison_id}",
            ))
        if baseline_id and baseline_id not in _as_string_set(comparison.get("required_controls")):
            findings.append(EvidenceFinding(
                "block", "row_method_role",
                f"result row {index + 1} baseline_id={baseline_id} is not required by comparison {comparison_id}",
            ))
        metric_ids = _as_string_set(row.get("metric_ids") or row.get("metric_id"))
        if not metric_ids or metric_ids - metrics:
            findings.append(EvidenceFinding(
                "block", "row_metric_mapping", f"result row {index + 1} has missing/unknown metric IDs",
            ))
        for claim_id in row_claims - unknown_claims:
            claim = claim_specs.get(claim_id) or {}
            claim_comparisons = _as_string_set(claim.get("comparison_ids"))
            claim_metrics = _as_string_set(claim.get("required_metric_ids"))
            if comparison_id not in claim_comparisons:
                findings.append(EvidenceFinding(
                    "block",
                    "row_claim_comparison_mismatch",
                    f"result row {index + 1} comparison {comparison_id or '<missing>'} "
                    f"is not declared for claim {claim_id}",
                ))
            missing_claim_metrics = claim_metrics - metric_ids
            if missing_claim_metrics:
                findings.append(EvidenceFinding(
                    "block",
                    "row_claim_metric_mismatch",
                    f"result row {index + 1} omits claim {claim_id} metric(s): "
                    + ", ".join(sorted(missing_claim_metrics)),
                ))
        required_bindings = (
            "configuration_manifest", "configuration_sha256",
            "dataset_snapshot", "dataset_snapshot_sha256", "selected_unit_ids",
            "raw_output_manifest", "raw_output_sha256",
            "metric_implementation", "metric_implementation_sha256",
            "execution_receipt", "execution_receipt_sha256",
        )
        missing = [key for key in required_bindings if not row.get(key)]
        if missing:
            findings.append(EvidenceFinding(
                "block", "row_provenance_missing", f"result row {index + 1} lacks: {', '.join(missing)}",
            ))
        status = str(row.get("status") or "").strip().lower()
        if status not in {"completed", "failed", "incomplete", "excluded"}:
            findings.append(EvidenceFinding(
                "block", "row_status_invalid", f"result row {index + 1} requires an explicit status",
            ))
        if status in {"failed", "incomplete"}:
            failures.append(cell_id or baseline_id or f"row-{index + 1}")
        task_ids = _as_string_set(row.get("selected_unit_ids"))
        role_id = cell_id or baseline_id
        for path_key, hash_key, label in (
            ("configuration_manifest", "configuration_sha256", "configuration manifest"),
            ("dataset_snapshot", "dataset_snapshot_sha256", "dataset snapshot"),
            ("raw_output_manifest", "raw_output_sha256", "raw-output manifest"),
            ("metric_implementation", "metric_implementation_sha256", "metric implementation"),
            ("execution_receipt", "execution_receipt_sha256", "execution receipt"),
        ):
            issue = _file_binding_issue(
                workspace,
                row.get(path_key),
                row.get(hash_key),
                label,
                binding_cache,
            )
            if issue:
                findings.append(EvidenceFinding(
                    "block", "row_provenance_stale",
                    f"result row {index + 1}: {issue}",
                ))
        if status == "completed":
            raw_output = _receipt_path(workspace, row.get("raw_output_manifest"))
            if raw_output is not None and raw_output not in checked_raw_outputs:
                checked_raw_outputs.add(raw_output)
                raw_issue = _raw_case_failure_issue(raw_output)
                if raw_issue:
                    findings.append(EvidenceFinding(
                        "block",
                        "raw_failure_unresolved",
                        raw_issue,
                    ))
            measured_metrics = row.get("metrics")
            if not isinstance(measured_metrics, Mapping):
                findings.append(EvidenceFinding(
                    "block", "row_metrics_missing",
                    f"completed result row {index + 1} requires a metrics object",
                ))
                measured_metrics = {}
            for metric_id in metric_ids:
                try:
                    value = float(measured_metrics.get(metric_id))
                    bounds = metric_specs[metric_id].get("range")
                    valid = (
                        math.isfinite(value)
                        and isinstance(bounds, list)
                        and len(bounds) == 2
                        and float(bounds[0]) <= value <= float(bounds[1])
                    )
                except (KeyError, TypeError, ValueError, OverflowError):
                    valid = False
                if not valid:
                    findings.append(EvidenceFinding(
                        "block", "row_metric_value_invalid",
                        f"completed result row {index + 1} metric {metric_id} is missing, non-finite, or outside its contract range",
                    ))
            if cell_id:
                present_cells.add(cell_id)
            if baseline_id:
                present_baselines.add(baseline_id)
            present_claims.update(row_claims)
            present_metrics.update(metric_ids)
            comparison_units.setdefault((comparison_id, role_id), set()).update(task_ids)
        evidence_mode = str(row.get("evidence_mode") or "").strip().lower()
        if evidence_mode not in EVIDENCE_MODES:
            findings.append(EvidenceFinding(
                "block", "row_evidence_mode", f"result row {index + 1} requires a valid evidence_mode",
            ))
        if evidence_mode == "end_to_end":
            missing_units = [uid for uid in task_ids if (uid, role_id) not in units]
            if missing_units:
                findings.append(EvidenceFinding(
                    "block", "row_execution_mapping",
                    f"result row {index + 1} has end_to_end units absent from execution manifest: {missing_units[:5]}",
                ))
        elif row.get("deterministic_pass") is not None:
            findings.append(EvidenceFinding(
                "block", "deterministic_pass_requires_end_to_end",
                f"result row {index + 1} reports deterministic_pass under evidence_mode={evidence_mode}",
            ))
        for claim_id in row_claims:
            claim = next(
                (
                    item for item in (contract.get("claims") or [])
                    if isinstance(item, Mapping) and item.get("claim_id") == claim_id
                ),
                {},
            )
            required_mode = str(claim.get("required_evidence_mode") or "").strip()
            if required_mode and evidence_mode != required_mode:
                findings.append(EvidenceFinding(
                    "block", "claim_evidence_mode_mismatch",
                    f"claim {claim_id} requires {required_mode} evidence but row {index + 1} is {evidence_mode}",
                ))
        repetition = row.get("repetition")
        if (
            status == "completed"
            and isinstance(repetition, int)
            and not isinstance(repetition, bool)
            and repetition > 0
        ):
            comparison_repetitions.setdefault((comparison_id, role_id), set()).add(repetition)
    for comparison_id, comparison in comparisons.items():
        required_cells = _as_string_set(comparison.get("required_cells"))
        required_controls = _as_string_set(comparison.get("required_controls"))
        missing_cells = required_cells - present_cells
        missing_controls = required_controls - present_baselines
        if missing_cells or missing_controls:
            findings.append(EvidenceFinding(
                "block", "comparison_coverage_missing",
                f"{comparison_id}: missing cells={sorted(missing_cells)} controls/baselines={sorted(missing_controls)}",
            ))
        if comparison.get("paired") is True:
            roles = sorted(required_cells | required_controls)
            observed = [(role, comparison_units.get((comparison_id, role), set())) for role in roles]
            if observed and any(unit_ids != observed[0][1] for _, unit_ids in observed[1:]):
                details = "; ".join(f"{role}={len(unit_ids)} units" for role, unit_ids in observed)
                findings.append(EvidenceFinding(
                    "block", "paired_units_mismatch", f"{comparison_id}: paired unit sets differ ({details})",
                ))
        try:
            required_repetitions = int(comparison.get("required_repetitions") or 0)
        except (TypeError, ValueError, OverflowError):
            required_repetitions = 0
        if required_repetitions <= 0:
            findings.append(EvidenceFinding(
                "block", "comparison_repetitions_invalid",
                f"{comparison_id}: required_repetitions must be a positive integer",
            ))
            continue
        for role in sorted(required_cells | required_controls):
            repetitions = comparison_repetitions.get((comparison_id, role), set())
            if len(repetitions) < required_repetitions:
                findings.append(EvidenceFinding(
                    "block", "comparison_repetitions_missing",
                    f"{comparison_id}/{role}: repetitions={len(repetitions)}/{required_repetitions}",
                ))
    required_baselines = {
        baseline
        for claim in (contract.get("claims") or [])
        if isinstance(claim, Mapping)
        for baseline in _as_string_set(claim.get("required_baseline_ids"))
    }
    required_metrics = {
        metric
        for claim in (contract.get("claims") or [])
        if isinstance(claim, Mapping)
        for metric in _as_string_set(claim.get("required_metric_ids"))
    }
    missing_summary = {
        "claims": sorted(claims - present_claims),
        "cells": sorted(cells - present_cells),
        "baselines": sorted(required_baselines - present_baselines),
        "metrics": sorted(required_metrics - present_metrics),
    }
    if any(missing_summary.values()):
        findings.append(EvidenceFinding(
            "block", "experiment_coverage_incomplete",
            "coverage table: " + " | ".join(
                f"{key}={','.join(values) if values else '-'}"
                for key, values in missing_summary.items()
            ),
        ))
    if failures:
        findings.append(EvidenceFinding(
            "info", "failed_rows_retained",
            "failed/incomplete rows retained for audit: " + ", ".join(sorted(failures)),
        ))
    return findings


def validate_evidence_bundle(
    paths: EvidenceBundlePaths,
) -> list[EvidenceFinding]:
    """Validate caller-resolved experiment artifacts without writing reports."""
    root = paths.workspace_root.resolve()
    contract_path = paths.contract
    if not contract_path.is_file() and not contract_path.is_symlink():
        return [EvidenceFinding(
            "block",
            "experiment_contract_missing",
            "experiment contract is absent",
        )]
    explicit_paths = (
        (contract_path, "contract", True),
        (paths.execution_manifest, "execution manifest", False),
        (paths.statistics_manifest, "statistics manifest", False),
        (paths.transformation_manifest, "transformation manifest", False),
        (paths.parser_manifest, "parser manifest", False),
        (paths.evaluator_manifest, "evaluator manifest", False),
        *((path, "result artifact", False) for path in paths.results),
    )
    path_findings = [
        EvidenceFinding("block", "evidence_input_unsafe", issue)
        for path, label, required in explicit_paths
        if (issue := _explicit_path_issue(
            root,
            path,
            label,
            required=required,
        ))
    ]
    if path_findings:
        return path_findings
    try:
        contract = _load_json(contract_path)
    except (OSError, json.JSONDecodeError) as exc:
        return [EvidenceFinding("block", "contract_invalid", f"experiment contract is unreadable: {exc}")]
    if not isinstance(contract, Mapping):
        return [EvidenceFinding("block", "contract_invalid", "experiment contract must be a JSON object")]
    findings = validate_contract_document(contract)
    contract_sha256 = _sha256(contract_path)
    execution_findings, units = _validate_execution_manifest(
        root,
        contract_sha256,
        paths.execution_manifest,
    )
    findings.extend(execution_findings)
    rows, parse_errors = _load_jsonl(paths.results)
    if parse_errors:
        findings.append(EvidenceFinding(
            "block", "result_rows_invalid", "invalid result rows: " + " | ".join(parse_errors[:5]),
        ))
    if not rows:
        findings.append(EvidenceFinding("block", "result_rows_missing", "contract has no canonical JSONL result rows"))
    else:
        findings.extend(_coverage_findings(root, contract, contract_sha256, rows, units))
    from .metrics import validate_metric_conformance
    from .provenance import validate_provenance_manifests
    from .sampling import validate_sampling_manifests
    from .statistics import validate_statistics_manifest

    findings.extend(validate_metric_conformance(root, contract))
    findings.extend(validate_sampling_manifests(root, contract))
    findings.extend(validate_statistics_manifest(
        root,
        contract,
        paths.statistics_manifest,
    ))
    findings.extend(validate_provenance_manifests(
        root,
        contract,
        transformation_manifest=paths.transformation_manifest,
        parser_manifest=paths.parser_manifest,
        evaluator_manifest=paths.evaluator_manifest,
    ))
    return findings


def build_evidence_report(
    contract_path: str | Path,
    input_paths: Iterable[str | Path],
    findings: Iterable[EvidenceFinding],
    *,
    relative_to: str | Path,
) -> dict[str, Any]:
    """Build a deterministic report from caller-selected evidence inputs."""
    root = Path(relative_to).resolve()
    contract = Path(contract_path)
    finding_list = list(findings)
    inputs = [Path(path) for path in input_paths]
    return {
        "schema_version": 1,
        "contract_sha256": _sha256(contract),
        "inputs_sha256": {
            path.relative_to(root).as_posix(): _sha256(path)
            for path in sorted(inputs)
        },
        "status": (
            "blocked"
            if any(item.severity == "block" for item in finding_list)
            else "passed"
        ),
        "findings": [item.__dict__ for item in finding_list],
    }
