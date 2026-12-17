#!/usr/bin/env python3
"""Check only contract field presence and local path existence."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

_SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SKILL.parent / "auto-research" / "scripts"))
from validation_common import hard_block, resolve_workspace

_EVIDENCE = {"inference_outputs", "metric_computation_code", "model_parameters",
             "inference_code", "inference_data", "training_data", "training_code"}
_NOTE = re.compile(r"^(not applicable|missing|不适用|缺失)\s*[:：]", re.I)
_URL = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


def validate_workspace(workspace, problem_id=None, experiment_id=None, *, contract_template=None):
    """Inspect contracts only, optionally scoped by problem and experiment ID.

    No lifecycle/index/version files are read. The new contract location is
    preferred; design/experiment_contract.json is accepted as a location fallback,
    but must contain the consolidated schema. Referenced files are not parsed.
    """
    root = Path(workspace).resolve()
    errors = []
    template_path = Path(contract_template) if contract_template is not None else _SKILL / "templates/experiment_contract.json"
    template = json.loads(template_path.read_text())

    def fail(label, message):
        errors.append(f"{label}: {message}")

    def shape(value, example, label, field=""):
        if value is None and field in {"iteration", "source_ref"}:
            return
        if field == "source_ref":
            if not isinstance(value, dict):
                fail(label, "must be an object or null")
            else:
                for key in ("experiment_id", "element_id"):
                    if key not in value:
                        fail(label, f"missing field {key}")
            return
        if isinstance(example, dict):
            if not isinstance(value, dict):
                fail(label, "must be an object containing the required fields")
                return
            inherited = value.get("source_ref") is not None
            for key, child in example.items():
                if key == "template":
                    continue
                if inherited and key in {"definition", "direction"}:
                    continue
                if key not in value:
                    fail(label, f"missing field {key}")
                else:
                    shape(value[key], child, f"{label}.{key}", key)
        elif isinstance(example, list):
            if not isinstance(value, list):
                fail(label, "must be a list")
                return
            if example:
                for i, child in enumerate(value):
                    shape(child, example[0], f"{label}[{i}]", field)
        # Scalar values and scientific meaning are deliberately not validated.

    def local_path(value, label):
        if not isinstance(value, str) or not value.strip():
            return  # Only paths actually supplied are checked.
        value = value.strip()
        if _URL.match(value) or _NOTE.match(value):
            return
        try:
            resolved = (root / value).resolve()
            if not resolved.is_relative_to(root):
                fail(label, f"path resolves outside workspace: {value}")
            elif not resolved.exists():
                fail(label, f"path does not exist: {value}")
        except (OSError, ValueError, RuntimeError) as exc:
            fail(label, f"cannot resolve path ({exc})")

    def paths(value, label, field=""):
        if isinstance(value, dict):
            for key, item in value.items():
                paths(item, f"{label}.{key}", key)
        elif isinstance(value, list):
            for i, item in enumerate(value):
                paths(item, f"{label}[{i}]", field)
        elif field == "history" or field in _EVIDENCE or field.endswith(("_path", "_paths")):
            local_path(value, label)
        elif isinstance(value, str):
            # In prose, check explicit Markdown links/backtick paths and standalone
            # workspace-relative paths, not arbitrary slash-delimited terminology.
            candidates = re.findall(r"\]\(([^)]+)\)|`([^`]+)`", value)
            for linked, quoted in candidates:
                candidate = linked or quoted
                if linked or candidate.startswith(("./", "../", "/", "problems/", "code/", "data/", "runs/")):
                    if not candidate.startswith("#"):
                        local_path(candidate.split("#", 1)[0], label)
            if not candidates and value.startswith(("./", "../", "/", "problems/", "code/", "data/", "runs/")):
                if not any(c.isspace() for c in value):
                    local_path(value, label)

    contracts = []
    for directory in sorted((root / "problems").glob("*/experiments/*")):
        if not directory.is_dir():
            continue
        if problem_id is not None and directory.parents[1].name != problem_id:
            continue
        if experiment_id is not None and directory.name != experiment_id:
            continue
        direct = directory / "experiment_contract.json"
        fallback = directory / "design/experiment_contract.json"
        if direct.exists() or fallback.exists():
            contracts.append(direct if direct.exists() else fallback)
    if not contracts:
        return [f"{root}: no experiment contract found in requested scope"]
    for contract in contracts:
        try:
            if not contract.resolve().is_relative_to(root):
                fail(str(contract), "contract resolves outside workspace")
                continue
            data = json.loads(contract.read_text())
        except (OSError, ValueError, UnicodeError, RuntimeError) as exc:
            fail(str(contract), f"cannot read contract JSON ({exc})")
            continue
        shape(data, template, str(contract))
        paths(data, str(contract))
    return errors


def main():
    # argv[2:] are framework stage metadata, not artifact IDs.
    argument = sys.argv[1] if len(sys.argv) > 1 else ""
    workspace = resolve_workspace(argument)
    if not workspace and argument and (Path(argument) / "problems").is_dir():
        workspace = argument
    if not workspace:
        return hard_block("Evaluation Setup workspace could not be resolved")
    errors = validate_workspace(workspace)
    if errors:
        return hard_block("Evaluation Setup contract field/path validation FAILED:\n" + "\n".join(f"- {e}" for e in errors))
    print("Evaluation Setup contract field/path validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
