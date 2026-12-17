# Variant Template Filling Guide

**Template:** [variant.template.md](../templates/variant.template.md)

**Output:** `problems/<pid>/experiments/<eid>/variants/<mid>.md`

Register the condition in protocol.registration.methods with role variant and include
its ID in protocol.methods. Reference this document from configuration.execution
when needed. Paths are workspace-relative. No method-version index is required.

| Section | How to fill it |
|---|---|
| Base Method and Study Purpose | Identify the base experiment, method, version, and tested commit; explain the study question. Cite registered Paper IDs for literature claims. |
| Controlled Changes | Specify the exact intervention, rationale, unchanged conditions, expected effect, and potential confounders. |
| Implementation | Describe actual code/configuration changes, interfaces, settings, and reproduction commands; link core implementation paths and explain deviations. |
| Verification and Limitations | Describe checks of the intervention and controls, actual evidence, and limits; distinguish expected effects from verified findings. |

Register this condition's full result, actual git_commit and seven evidence categories
directly in experiment_contract.json. This document explains the intervention and
execution; reference the contract rather than copying metrics/evidence tables.
