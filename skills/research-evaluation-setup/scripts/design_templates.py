"""Load frozen schemas for legacy split-file workspace validation."""
import json
from pathlib import Path


def load_design_templates():
    root = Path(__file__).resolve().parent / "legacy_templates"
    names = {"contract": "experiment_contract.json", "methods": "methods.template.json",
             "datasets": "datasets.template.json", "metrics": "metrics.template.json"}
    return {key: json.loads((root / name).read_text()) for key, name in names.items()}
