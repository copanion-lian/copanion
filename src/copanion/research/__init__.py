"""Reusable primitives for machine-verifiable empirical research."""

from .claims import ClaimAuditPaths, validate_claim_audit
from .evidence import (
    EvidenceBundlePaths,
    EvidenceFinding,
    build_evidence_report,
    validate_contract_document,
    validate_contract_file,
    validate_evidence_bundle,
)
from .provenance import commit_transform
from .publication import (
    PublicationInputs,
    inspect_latex_log,
    inspect_pdf_geometry,
    inspect_pdf_layout,
    validate_pdf_layout_report,
)

__all__ = [
    "EvidenceBundlePaths",
    "EvidenceFinding",
    "ClaimAuditPaths",
    "PublicationInputs",
    "build_evidence_report",
    "commit_transform",
    "inspect_latex_log",
    "inspect_pdf_geometry",
    "inspect_pdf_layout",
    "validate_claim_audit",
    "validate_evidence_bundle",
    "validate_contract_document",
    "validate_contract_file",
    "validate_pdf_layout_report",
]