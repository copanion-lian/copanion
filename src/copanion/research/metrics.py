"""Contract-derived metric conformance checks."""

from __future__ import annotations

import json
from pathlib import Path
import math
from typing import Any, Mapping

from .evidence import EvidenceFinding, _file_binding_issue


REQUIRED_CHECKS = {
    "hand_calculated",
    "declared_range",
    "degenerate_inputs",
    "normalization",
    "trivial_adversarial_differentiation",
}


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


def validate_metric_conformance(
    workspace: str | Path,
    contract: Mapping[str, Any],
) -> list[EvidenceFinding]:
    root = Path(workspace).resolve()
    findings: list[EvidenceFinding] = []
    for metric in contract.get("metrics") or []:
        if not isinstance(metric, Mapping):
            continue
        metric_id = str(metric.get("metric_id") or "?")
        test_path = _safe_path(root, metric.get("implementation_test"))
        if test_path is None or not test_path.is_file():
            findings.append(EvidenceFinding(
                "block", "metric_test_missing",
                f"metric {metric_id} has no current implementation-test receipt",
            ))
            continue
        try:
            receipt = json.loads(test_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            findings.append(EvidenceFinding(
                "block", "metric_test_invalid", f"metric {metric_id} test receipt is unreadable: {exc}",
            ))
            continue
        if receipt.get("_template") is True:
            findings.append(EvidenceFinding(
                "block", "metric_template_unresolved",
                f"metric {metric_id} test receipt is still a generated template",
            ))
        implementation_issue = _file_binding_issue(
            root,
            receipt.get("implementation_path"),
            receipt.get("implementation_sha256"),
            f"metric {metric_id} implementation",
        )
        raw_output_issue = _file_binding_issue(
            root,
            receipt.get("raw_output_path"),
            receipt.get("raw_output_sha256"),
            f"metric {metric_id} raw test output",
        )
        if implementation_issue or raw_output_issue:
            findings.append(EvidenceFinding(
                "block", "metric_test_provenance",
                implementation_issue or raw_output_issue or "metric test provenance failed",
            ))
        raw_output_path = _safe_path(root, receipt.get("raw_output_path"))
        try:
            raw_output = json.loads(
                raw_output_path.read_text(encoding="utf-8")
                if raw_output_path is not None else "{}"
            )
        except (OSError, json.JSONDecodeError, ValueError):
            raw_output = {}
        if (
            receipt.get("status") != "passed"
            or receipt.get("exit_code") != 0
            or raw_output.get("status") != "passed"
            or raw_output.get("fixtures") != receipt.get("fixtures")
        ):
            findings.append(EvidenceFinding(
                "block", "metric_test_execution",
                f"metric {metric_id} test receipt is not reproduced by its raw output",
            ))
        passed = {
            str(item).strip() for item in (receipt.get("passed_checks") or [])
            if str(item).strip()
        }
        applicable = set(REQUIRED_CHECKS)
        if metric.get("symmetric") is True:
            applicable.add("symmetry")
        if metric.get("identity_property") is True:
            applicable.add("identity")
        missing = applicable - passed
        declared_range = metric.get("range")
        observed_range = receipt.get("declared_range")
        if declared_range != observed_range:
            missing.add("declared_range_matches_contract")
        if metric.get("log_base") != receipt.get("log_base"):
            missing.add("log_base_matches_contract")
        if receipt.get("status") != "passed" or missing:
            findings.append(EvidenceFinding(
                "block", "metric_conformance_failed",
                f"metric {metric_id} failed contract-derived checks: {', '.join(sorted(missing)) or 'status'}",
            ))
        fixtures = receipt.get("fixtures")
        if not isinstance(fixtures, list) or not fixtures:
            findings.append(EvidenceFinding(
                "block", "metric_fixtures_missing",
                f"metric {metric_id} has no hand-calculated numerical fixtures",
            ))
        else:
            for fixture in fixtures:
                if not isinstance(fixture, Mapping):
                    findings.append(EvidenceFinding(
                        "block", "metric_fixture_invalid", f"metric {metric_id} has a malformed fixture",
                    ))
                    continue
                try:
                    actual = float(fixture.get("actual"))
                    expected = float(fixture.get("expected"))
                    tolerance = float(fixture.get("tolerance", 1e-9))
                except (TypeError, ValueError, OverflowError):
                    actual = expected = tolerance = math.nan
                if (
                    not all(math.isfinite(value) for value in (actual, expected, tolerance))
                    or tolerance < 0
                    or abs(actual - expected) > tolerance
                ):
                    findings.append(EvidenceFinding(
                        "block", "metric_fixture_failed",
                        f"metric {metric_id} fixture {fixture.get('name') or '?'}: actual={fixture.get('actual')} expected={fixture.get('expected')}",
                    ))
    for parameter in contract.get("tuning_parameters") or []:
        if not isinstance(parameter, Mapping):
            continue
        parameter_id = str(parameter.get("parameter_id") or "?")
        generation = parameter.get("affects_generation") is True
        metric = parameter.get("affects_metric") is True
        if not generation and not metric:
            findings.append(EvidenceFinding(
                "block", "tuning_parameter_no_effect",
                f"tuning parameter {parameter_id} affects neither generation nor scoring",
            ))
        elif not generation and metric and parameter.get("tuning_mode") != "offline_rescore":
            findings.append(EvidenceFinding(
                "block", "tuning_requires_offline_rescore",
                f"metric-only parameter {parameter_id} must reuse frozen predictions and use offline_rescore",
            ))
    return findings