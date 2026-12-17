# Writing Plan Template Filling Guide

Use [../templates/writing-plan.template.json](../templates/writing-plan.template.json) to create
`problems/<problem_id>/paper/writing_plan.json` under the research workspace. Links to skill
resources remain skill-relative. If a description includes an artifact path, write it relative
to the workspace root, without an absolute path or a literal `<workspace>` prefix.

Read the user's requirements, selected publication template, reference-paper learning notes, and
available research outcomes and evidence to determine the actual manuscript sections, their
order, and their writing goals. The JSON file is the manuscript plan; no separate Markdown plan
is required.

The template has three parts: `main_text`, `appendix`, and `overall`. Replace the example
entries in both section arrays with the actual sections needed by the paper type, venue, and
available evidence. Retain the separate `overall` object for whole-manuscript revision; it is
not a section. When creating an initial plan, set every section status and `overall.status` to
`pending`. On re-entry, preserve existing writing/review statuses; this stage must not newly
assign `active` or `completed`.

## `writing-plan.template.json`

**Output:** `problems/<problem_id>/paper/writing_plan.json`

Fill `main_text[]` with the main-text sections and `appendix[]` with the appendix sections. Each
entry requires `section_number`, `name`, `status`, and `description`. Fill `overall` with its
revision status and manuscript-specific revision goals. Required fields must not be `null` or
empty; a completed initial plan must include its actual sections. Keep the `appendix` field even
when no appendix is appropriate: use `[]` only when the venue or paper scope warrants omission,
and explain why in `overall.description`. The template has no `template` field to remove.

| Field | How to fill it |
|---|---|
| `main_text` | Array of main-text sections in manuscript order. Expand the example to match the actual paper structure. |
| `main_text[].section_number` | Unique positive integer representing the section's number in the main text. |
| `main_text[].name` | Actual reader-facing section title, chosen from the research problem, supported outcomes, and writing references. |
| `main_text[].status` | Set to `pending` in this planning stage. Only downstream stages may assign `active` or `completed`. |
| `main_text[].description` | Specific writing goals: purpose, arguments, evidence and citations, planned visuals, and content/presentation checks. |
| `appendix` | Array of appendix sections in manuscript order, planned explicitly from available supporting material. |
| `appendix[].section_number` | Unique appendix letter such as `A` or `B`, matching the venue's appendix numbering. |
| `appendix[].name` | Actual reader-facing appendix title; keep section names unique across both arrays so review targets remain unambiguous. |
| `appendix[].status` | Set to `pending`, following the same later-stage transitions as main-text sections. |
| `appendix[].description` | Supporting technical details, implementation settings, additional verified results or derivations, sources, visuals, checks, and links to the main-text sections they support. |
| `overall` | Separate object tracking whole-manuscript revision after main-text and appendix writing is complete. Do not assign it a section number or add it to either array. |
| `overall.status` | Set to `pending`. Downstream stages may activate overall revision only after every entry in both arrays is completed. |
| `overall.description` | Goals for revising both parts and checking the whole paper, including coherence, terminology, evidence, citations, presentation, main-text/appendix cross-references, and venue length rules. |

### Status values

The full writing pipeline uses `pending`, `active`, and `completed` for both main-text sections,
appendix sections, and `overall`. **This planning stage initializes new entries as `pending` and
preserves existing statuses on re-entry.** The other values below describe later-stage updates:

| Status | When to use it |
|---|---|
| `pending` | The writing or revision work has not started. |
| `active` | The section or overall phase has started and is being written, checked, or revised. Keep this status throughout review and any further revision rounds until acceptance. |
| `completed` | Applicable checks pass and Paper Review accepts the section or the current complete manuscript. |

Planning completion does not imply writing completion. Paper Plan initializes the plan; Paper
Draft and Paper Review update its statuses as the work actually proceeds. Do not mark a section
`completed` merely because its outline exists or its prose has been generated.

The usual transition is `pending` → `active` → `completed`. Review findings keep the current
work `active`; they do not introduce another status value.

### Section descriptions

Write actionable instructions for the planned manuscript rather than retaining generic example
text. Describe what the reader should understand, which supported claims the section should
establish, and which sources or visuals are needed. Refer to verified citation keys and existing
evidence paths when useful. Include the necessary evidence mapping and planning rationale in the
relevant section description.

Plan only material supported by available evidence. Record important gaps and claim boundaries
explicitly rather than describing missing results as if they already exist. Adapt section names
and descriptions for surveys or other paper types instead of requiring empirical sections in
every manuscript.

Plan the appendix with the same specificity as the main text. Assign supporting details there
when useful, identify the main-text claims they support, and plan explicit cross-references.
Keep essential arguments and evidence needed to understand the contributions in the main text.
Do not plan unsupported new results or treat the appendix as an unspecified place for leftover
material.

### Overall revision

Complete main-text writing and review, then appendix writing and review, before entering
`overall`. Follow array order within each part; numbering identifies the manuscript sections.
Once every entry in both arrays is `completed`, the overall phase may revise any main-text or
appendix section in the same round.

Use the overall description to identify the manuscript's full-paper revision goals. These may
include reconciling the Introduction and Conclusion with the results, removing repetition across
sections, unifying notation, strengthening supported analysis, or improving figure placement and
page allocation.

Repeat writing, content/presentation review, and progress analysis until the current manuscript
meets the applicable requirements and whole-manuscript checks pass. There is no fixed number of
overall revision rounds. All sections being `completed` allows this phase to start; it does not
justify marking `overall` as `completed`.

During overall revision, section statuses retain the accepted initial section pass. Track
subsequent changes and unresolved findings through `overall` and the review reports, and recheck
affected sections and cross-section effects. Do not return to the initial chapter-writing phase
solely because overall revision changes a previously completed section. If later changes
invalidate whole-manuscript acceptance, reopen `overall` as `active`.

### Updates on re-entry

Read the existing JSON plan before editing it. Preserve valid section entries and descriptions,
and update only the work affected by changes in scope, structure, evidence, or review findings.
Keep section numbers and names aligned with the planned manuscript, and update descriptions to
reflect structural changes and their reasons. Initialize new entries as `pending`; preserve
statuses already assigned by drafting and review.

When updating a legacy plan with only `sections`, move those entries to `main_text` while
preserving their content and existing writing/review statuses, and add the appendix plan. Newly
planned entries must have `pending` status; do not reset accepted work merely to change the
structure.

Verify that the output is valid JSON, section numbers are unique within each array, section
names are unique across both arrays, all required fields are present, all new planning-stage
statuses are `pending`, and `overall` remains separate from both arrays. Check that descriptions
reflect the actual manuscript rather than unchanged template examples.
