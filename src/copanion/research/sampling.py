"""Recompute sampling and split-role guarantees from frozen source data."""

from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from .evidence import EvidenceFinding


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_path(root: Path, value: Any) -> Path | None:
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
    return resolved


def _load_rows(path: Path) -> list[dict[str, Any]]:
    if path.suffix == ".jsonl":
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("population JSONL contains a non-object row")
                rows.append(value)
        return rows
    value = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(value, dict):
        value = value.get("rows")
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("population JSON must be a list of objects or {'rows': [...]}")
    return value


def validate_sampling_manifests(
    workspace: str | Path,
    contract: Mapping[str, Any],
) -> list[EvidenceFinding]:
    root = Path(workspace).resolve()
    findings: list[EvidenceFinding] = []
    units_by_role: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for spec in contract.get("sampling_specs") or []:
        if not isinstance(spec, Mapping):
            continue
        spec_id = str(spec.get("sampling_spec_id") or "?")
        dataset_id = str(spec.get("dataset_id") or spec_id)
        manifest_path = _safe_path(root, spec.get("manifest"))
        if manifest_path is None or not manifest_path.is_file():
            findings.append(EvidenceFinding(
                "block", "sampling_manifest_missing", f"sampling spec {spec_id} has no manifest",
            ))
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            population_path = _safe_path(root, manifest.get("population_artifact"))
            if population_path is None or not population_path.is_file():
                raise ValueError("population artifact is missing or outside the workspace")
            population = _load_rows(population_path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            findings.append(EvidenceFinding(
                "block", "sampling_manifest_invalid", f"sampling spec {spec_id} is unreadable: {exc}",
            ))
            continue
        if manifest.get("schema_version") != 1 or manifest.get("sampling_spec_id") != spec_id:
            findings.append(EvidenceFinding(
                "block", "sampling_manifest_binding", f"sampling manifest does not bind sampling spec {spec_id}",
            ))
        if manifest.get("_template") is True:
            findings.append(EvidenceFinding(
                "block", "sampling_template_unresolved",
                f"sampling spec {spec_id} is still a generated template",
            ))
        if manifest.get("population_sha256") != _sha256(population_path):
            findings.append(EvidenceFinding(
                "block", "sampling_population_stale", f"sampling spec {spec_id} population hash is stale",
            ))
        if manifest.get("population_row_count") != len(population):
            findings.append(EvidenceFinding(
                "block", "sampling_population_count", f"sampling spec {spec_id} population row count is not reproducible",
            ))
        row_field = str(spec.get("row_id_field") or "row_id")
        unit_field = str(spec.get("independent_unit_field") or "independent_unit_id")
        cluster_field = str(spec.get("cluster_unit_field") or unit_field)
        stratum_fields = [str(item) for item in (spec.get("stratum_fields") or [])]
        population_ids = [
            str(row.get(row_field))
            for row in population if row.get(row_field) is not None
        ]
        duplicate_population_ids = sorted(
            identifier
            for identifier, count in Counter(population_ids).items()
            if count > 1
        )
        if len(population_ids) != len(population) or duplicate_population_ids:
            findings.append(EvidenceFinding(
                "block", "sampling_population_ids_invalid",
                f"sampling spec {spec_id} has missing/duplicate population row IDs: {duplicate_population_ids[:5]}",
            ))
            continue
        by_id = {str(row.get(row_field)): row for row in population}
        selected_ids = [str(item) for item in (manifest.get("selected_ids") or [])]
        missing_ids = sorted(set(selected_ids) - set(by_id))
        duplicate_selected_ids = sorted(
            identifier
            for identifier, count in Counter(selected_ids).items()
            if count > 1
        )
        if not selected_ids or missing_ids or duplicate_selected_ids:
            findings.append(EvidenceFinding(
                "block", "sampling_selected_ids",
                f"sampling spec {spec_id} has missing/unknown/duplicate selected IDs: "
                f"unknown={missing_ids[:5]} duplicate={duplicate_selected_ids[:5]}",
            ))
            continue
        selected = [by_id[item] for item in selected_ids]
        units = {str(row.get(unit_field) or "") for row in selected} - {""}
        clusters = {str(row.get(cluster_field) or "") for row in selected} - {""}
        minimum_units = int(spec.get("minimum_unique_units") or 1)
        minimum_clusters = int(spec.get("minimum_unique_clusters") or 1)
        if len(units) < minimum_units or len(clusters) < minimum_clusters:
            findings.append(EvidenceFinding(
                "block", "sampling_information_insufficient",
                f"{spec_id}: rows={len(selected_ids)} units={len(units)}/{minimum_units} clusters={len(clusters)}/{minimum_clusters}",
            ))
        cluster_counts = Counter(str(row.get(cluster_field) or "") for row in selected)
        largest_share = max(cluster_counts.values(), default=0) / max(1, len(selected))
        maximum_share = float(spec.get("maximum_cluster_share") or 1.0)
        if largest_share > maximum_share:
            findings.append(EvidenceFinding(
                "block", "sampling_cluster_concentration",
                f"{spec_id}: largest cluster share {largest_share:.3f} exceeds {maximum_share:.3f}",
            ))
        targets = spec.get("stratum_targets") or {}
        tolerance = int(spec.get("stratum_count_tolerance") or 0)
        for field in stratum_fields:
            realized = Counter(str(row.get(field)) for row in selected)
            planned = targets.get(field) if isinstance(targets, Mapping) else None
            if isinstance(planned, Mapping):
                drift = {
                    str(value): (int(count), realized.get(str(value), 0))
                    for value, count in planned.items()
                    if abs(realized.get(str(value), 0) - int(count)) > tolerance
                }
                if drift:
                    findings.append(EvidenceFinding(
                        "block", "sampling_strata_mismatch",
                        f"{spec_id}/{field} planned->realized mismatch: {drift}",
                    ))
        roles = manifest.get("split_roles") or {}
        if isinstance(roles, Mapping):
            for role, role_ids in roles.items():
                if not isinstance(role_ids, list):
                    findings.append(EvidenceFinding(
                        "block", "sampling_split_role_invalid",
                        f"{spec_id}: split role {role} must be a list of row IDs",
                    ))
                    continue
                normalized_role_ids = [str(item) for item in role_ids]
                unknown_role_ids = sorted(set(normalized_role_ids) - set(by_id))
                duplicate_role_ids = sorted(
                    identifier
                    for identifier, count in Counter(normalized_role_ids).items()
                    if count > 1
                )
                outside_selection = sorted(set(normalized_role_ids) - set(selected_ids))
                if unknown_role_ids or duplicate_role_ids or outside_selection:
                    findings.append(EvidenceFinding(
                        "block", "sampling_split_role_invalid",
                        f"{spec_id}: split role {role} has unknown={unknown_role_ids[:5]} "
                        f"duplicate={duplicate_role_ids[:5]} outside_selection={outside_selection[:5]}",
                    ))
                    continue
                for row_id in normalized_role_ids:
                    row = by_id.get(str(row_id))
                    if row is not None:
                        units_by_role[dataset_id][str(role)].add(str(row.get(unit_field) or ""))
        required_roles = set(str(item) for item in (spec.get("disjoint_split_roles") or []))
        missing_roles = sorted(
            role for role in required_roles
            if not isinstance(roles, Mapping)
            or not isinstance(roles.get(role), list)
            or not roles.get(role)
        )
        if missing_roles:
            findings.append(EvidenceFinding(
                "block", "sampling_split_roles_missing",
                f"{spec_id}: required split roles are absent or empty: {missing_roles}",
            ))
        for role in required_roles:
            for other in required_roles:
                if role >= other:
                    continue
                overlap = units_by_role[dataset_id][role] & units_by_role[dataset_id][other]
                if overlap:
                    findings.append(EvidenceFinding(
                        "block", "sampling_split_overlap",
                        f"{spec_id}: split roles {role}/{other} overlap on {len(overlap)} independent units",
                    ))
    return findings