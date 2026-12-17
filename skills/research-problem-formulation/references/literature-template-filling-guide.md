# Selected Paper Template Filling Guide

## Path convention

All local paths in output records and reports must be relative to the research
workspace, not to the JSON file, skill folder, or problem directory. For example,
use `problems/D1/idea/problem.md` or `problems/D1/idea/literature/papers/P1.pdf`. Do not use absolute
paths, `~`, a literal `<workspace>` prefix, or paths that escape the workspace.
Every populated local file path must refer to an existing file. Use `null` for
`full_text_path` when no local full text is saved. Web URLs remain URLs; links
to templates in this guide remain relative to the skill resource directory.

Use this guide to register only screened, verified, retained papers.

Store file paths relative to the research workspace. Remove `"template": true`,
replace placeholders, preserve valid JSON, and use stable unique Paper IDs.
Record metadata from retrieved sources only; leave unavailable optional fields
as `null`. Keep source URLs and full-text paths to support verification.

## `papers.template.json`

**Output:** `problems/<problem_id>/idea/literature/paper.json`

Each object in `problems/<problem_id>/idea/literature/paper.json` records one included paper after
screening, verification, and cross-search deduplication. Add one entry to
`papers` for each retained canonical paper.

| Field | How to fill it |
|---|---|
| `template` | Remove this field from the completed output. |
| `papers` | Non-empty array containing the retained canonical papers. |
| `papers[].id` | Required stable unique Paper ID, such as `P1`. It cannot be `null`. |
| `papers[].title` | Required verified paper title. It cannot be `null`. |
| `papers[].authors` | Required non-empty ordered array of verified author names. It cannot be `null`. |
| `papers[].year` | Required verified publication year as a positive integer. It cannot be `null`. |
| `papers[].venue` | Journal, conference, repository, or other publication source; use `null` when unavailable. |
| `papers[].abstract` | Retrieved abstract; use `null` when unavailable. Do not substitute an inferred summary. |
| `papers[].url` | Stable page for the paper, such as a publisher, DOI, arXiv, or repository URL; use `null` when unavailable. |
| `papers[].bibtex` | Complete BibTeX entry when available; otherwise use `null`. |
| `papers[].full_text_path` | Workspace-relative path to a downloaded full text; use `null` when no full text was stored. |

`problems/<problem_id>/idea/literature/paper.json` is the problem-specific research and writing library, not
the final bibliography. Apply the retention criteria above. Later
Solution Survey supplementary searches add newly discovered papers to this file rather
than creating another registry. Merge duplicates and correct metadata from
retrieved sources. Remove records only for concrete exclusion grounds.

Downloaded full texts are optional. Store them under
`problems/<problem_id>/idea/literature/papers/`, name them by the paper's `id`, and record the
corresponding path in `full_text_path`.

## Final consistency check

1. Only selected, verified papers are registered; Paper IDs are unique.
2. Duplicate papers are merged and optional missing metadata is not invented.
3. Every non-null full-text path points to an existing file.
4. No placeholder text or `"template": true` remains.

Paper IDs are resolved within the target problem's `paper.json`. The two
stages reuse that same registry. When reusing papers for a replacement problem,
copy relevant verified entries with their IDs and keep workspace-relative
source paths valid; do not duplicate downloads unnecessarily.
