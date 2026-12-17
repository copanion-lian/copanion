"""Path-agnostic versioned research contract shapes."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any


_CLAIM_TEXT = "Replace this example claim with the falsifiable empirical claim."


@dataclass(frozen=True)
class ContractArtifactPaths:
    """Artifact references embedded in a generated contract document."""

    sampling_manifest: str
    metric_test: str


def canonical_contract_template(paths: ContractArtifactPaths) -> dict[str, Any]:
    """Return the generic schema-v1 contract shape for caller-supplied paths."""
    return {
        "schema_version": 1,
        "template": True,
        "claims": [{
            "claim_id": "H1",
            "claim_text_sha256": hashlib.sha256(
                _CLAIM_TEXT.encode("utf-8")
            ).hexdigest(),
            "comparison_ids": ["main_comparison"],
            "required_baseline_ids": ["trivial_baseline"],
            "required_metric_ids": ["primary_metric"],
            "minimum_effect_rule": "method_better_than_all_required_baselines",
            "uncertainty_spec_id": "primary_uncertainty",
            "required_evidence_mode": "response_only",
        }],
        "comparisons": [{
            "comparison_id": "main_comparison",
            "paired": True,
            "independent_unit": "item_id",
            "cluster_unit": None,
            "sampling_spec_id": "primary_sample",
            "required_cells": ["method"],
            "required_controls": ["trivial_baseline"],
            "required_repetitions": 1,
        }],
        "metrics": [{
            "metric_id": "primary_metric",
            "direction": "higher",
            "range": [0.0, 1.0],
            "log_base": None,
            "implementation_test": paths.metric_test,
        }],
        "cells": [{"cell_id": "method", "method_role": "proposed"}],
        "baselines": [{
            "baseline_id": "trivial_baseline",
            "baseline_role": "null",
        }],
        "sampling_specs": [{
            "sampling_spec_id": "primary_sample",
            "dataset_id": "dataset",
            "manifest": paths.sampling_manifest,
            "row_id_field": "row_id",
            "independent_unit_field": "item_id",
            "cluster_unit_field": "item_id",
            "minimum_unique_units": 1,
            "minimum_unique_clusters": 1,
        }],
        "uncertainty_specs": [{
            "uncertainty_spec_id": "primary_uncertainty",
            "comparison_id": "main_comparison",
            "metric_id": "primary_metric",
            "independent_unit": "item_id",
            "cluster_unit": "",
            "method": "paired_bootstrap",
            "minimum_resamples": 100,
            "confidence_level": 0.95,
            "null_value": 0.0,
            "effect_direction": "positive_is_better",
        }],
        "evaluator_specs": [],
        "parser_specs": [],
        "transformation_specs": [],
        "tuning_parameters": [],
    }
