# paper_latex_templates

Bundled writing scaffolds with official venue style files. The main `.tex` files are locally
simplified, not the official instruction documents.

| Directory | Version | Entry file | Official source |
|---|---|---|---|
| `ACL/` | ACL-family; verified 2026-09-21 | `acl.tex` | [ACL style files](https://github.com/acl-org/acl-style-files) |
| `ICLR/` | ICLR 2027 | `iclr2027_conference.tex` | [ICLR template and instructions][iclr2027] |
| `ICML/` | ICML 2026 | `icml.tex` | [Official style package](https://media.icml.cc/Conferences/ICML2026/Styles/icml2026.zip) |
| `NeurIPS/` | NeurIPS 2026 | `neurips.tex` | [Official style package][formatting-instructions-for-neurips-2026] |
| `generic/` | Generic article | `generic.tex` | Not venue-specific |

The four venue scaffolds default to anonymous submission mode. Their bundled `.sty` and `.bst`
files match the official sources checked on 2026-09-21. ICLR's optional math macros and example
bibliography are omitted. NeurIPS includes the official `checklist.tex`; complete its answers
and justifications and remove its introductory instruction block before submission. Its scaffold
defaults to the anonymous Main Track; select another track only when required by the task.

Copy the selected directory's contents into the paper workspace and use its entry file as
`main.tex`. Replace placeholder text and fill `references.bib` with verified sources; do not
overwrite an existing manuscript bibliography. Section headings are a starting point, not a
mandatory paper structure.

Follow `research-paper-draft` for template selection. Prefer the current official template for
the requested venue and year; these bundles are fallbacks, not a guarantee of current submission
compliance. Consult the linked official instructions for page limits, required sections and
checklists, and submission requirements. Do not modify official style files to change
formatting.

[iclr2027]: https://github.com/ICLR/Master-Template/tree/46ed6f4c6cef5b175dde23639e77d44c3463b230/iclr2027
[formatting-instructions-for-neurips-2026]: https://media.neurips.cc/Conferences/NeurIPS2026/Formatting_Instructions_For_NeurIPS_2026.zip
