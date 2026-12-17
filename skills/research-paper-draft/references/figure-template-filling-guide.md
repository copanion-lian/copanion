# Figure Template Filling Guide

Store filesystem paths in output fields relative to the workspace, not the record, Attempt, or
experiment directory. Do not store absolute paths or a literal `<workspace>` prefix. Preserve
URLs and prescribed empty/null values. Links to skill resources such as `../templates/...`
remain skill-relative.

Use [`../templates/figure.template.json`](../templates/figure.template.json) to create
`problems/<problem_id>/paper/figures/figure.json`. Remove the top-level `template` field from
the completed file.

## `figure.template.json`

**Output:** `problems/<problem_id>/paper/figures/figure.json`

| Field | How to fill it |
|---|---|
| `template` | Remove this field from the completed output. |
| `figures` | Register every figure included in the manuscript. Do not register decorative, discarded, or otherwise unused figures. Use `[]` when the manuscript contains no figures. |
| `figures[].id` | Assign a stable, unique Figure ID such as `F1`. Use it consistently in the filename or LaTeX label so the registry can be matched to the manuscript figure. |
| `figures[].description` | Briefly describe the visible content. For `imagegen`, also identify the selected asset and compared versions, and summarize why it wins on visual appeal, information richness, and overall composition. Use workspace-relative asset paths; retain unused candidates on disk without separate registry entries. |
| `figures[].figure_type` | Use `conceptual` for ideas, Methods, workflows, motivations, or illustrative examples; use `evidence` for experimental or analysis evidence. |
| `figures[].generation_method` | Use `imagegen` for `conceptual` figures generated with `text2image`; use `python` for programmatically created `evidence` figures. |
| `figures[].path` | For `python`, provide the workspace-relative path to the Python plotting or composition code, such as `problems/<problem_id>/paper/plot/F2_results.py`. For `imagegen`, use `""`. Do not use the rendered image, prompt, or manifest path. |

Every field in each `figures[]` entry is required and non-null; only `path` may use the
documented empty string.

## Figure Code Location

- Store every Python script used to create or assemble a manuscript figure under
  `problems/<problem_id>/paper/plot/`. Do not place figure-generation code under
  `problems/<problem_id>/paper/figures/`, `code/`, `analysis/`, or an experiment-stage
  directory.
- Keep rendered manuscript figures and image-generation prompts or provenance under
  `problems/<problem_id>/paper/figures/`; `problems/<problem_id>/paper/plot/` is reserved for
  the code that produces or assembles those figures.
- Use a stable, descriptive script name and keep its registry `path` current when a script is
  renamed or replaced.
- The registered script must contain the executable code that reproduces the figure. A comment,
  placeholder, or provenance note is not plotting code.

## Grounding

- Conceptual and explanatory figures must remain consistent with the applicable research
  framing, literature, Method Design, and manuscript claims.
- Evidence and result figures must reproduce eligible Run, Analysis, or case-study evidence; do
  not add unsupported values, outputs, or relationships.
- Update the registry whenever a figure or its description, type, generation method, or code
  path changes.
