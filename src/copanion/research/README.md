# Research Primitives

This package contains reusable, machine-verifiable operations for empirical
research. It models claims, comparisons, cells, baselines, metrics, independent
units, clusters, receipts, sampling, statistics, provenance, and publication
layout.

All public operations accept documents or caller-resolved paths. The package
does not discover a project layout, sequence work, parse task state, persist
workflow reports, or decide whether a larger process is complete.

## Main APIs

- `validate_contract_document` checks generic claim/comparison/metric and
  sampling/statistics references.
- `validate_evidence_bundle` checks caller-supplied execution and result
  artifacts against a contract.
- `build_evidence_report` constructs a deterministic report value without
  writing it.
- `validate_claim_audit` checks evidence-bound claim dispositions.
- `inspect_pdf_layout` and `validate_pdf_layout_report` inspect explicit
  publication inputs.
- `commit_transform` provides an immutable content-addressed transform record.

## Invariants

- Relative artifact paths must remain within the caller-supplied safety root,
  must not traverse symlinks, and are paired with current SHA-256 hashes.
- Only `completed` rows prove experiment coverage. Failed/incomplete rows remain
  visible as diagnostics; excluded rows never satisfy required coverage.
- `end_to_end` evidence requires clean-state artifacts plus successful execution
  and verifier receipts. Lexical response predicates are not deterministic task
  verifiers.
- Sampling and statistics are recomputed from frozen source rows and use the
  contract's independent/cluster units.
- Findings describe objective document or artifact defects. Callers decide how
  those findings affect their own workflow or policy.
