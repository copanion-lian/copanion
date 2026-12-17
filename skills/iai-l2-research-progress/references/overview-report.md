# Research Progress Overview Content

## Goal

Read the supplied frozen `progress_snapshot.current` and its referenced evidence
files. Organize milestones, barriers, and next steps into clear, user-readable
report points that summarize the research progress to date, and output the complete
Markdown report in the conversation. Milestone, Barriers, and Next steps are
optional sections, each containing 0–3 points. Omit sections with no substantive
content; do not add points to fill the quota. Each included point contains:

| Component | Content |
| --- | --- |
| Description | Briefly summarize the achievement, obstacle, or planned action and its significance, retaining essential results, qualifications, or dependencies. Ground the summary in the evidence without a separate Extracted evidence section. |
| Evidence paths | List the original workspace-relative source paths with readable labels and useful locations, such as sections, functions, result IDs, or verified lines. |

Prepare a concise overview, not a detailed investigation narrative. Prefer short
points, core code snippets, and compact result tables over prose paragraphs.
Retain essential caveats and evidence; leave extended explanations and additional
supporting detail for the user's Query Details request.

Also consider the supplied stage, workflow progress, elapsed time, and cost
metadata. L2 owns the complete content selection: consolidate useful runtime
context into a brief **Run overview** at the beginning, separate from research
achievements. Provide a short headline summarizing current research progress
for its display title. Include available workflow completion, active stage, elapsed time,
and cost once; omit unavailable values and redundant metadata.
Retain the explicit completed-step count and total planned-step count when
supplied, so L2 can specify an accurate progress bar; do not substitute the
active stage's ordinal or assume the total is always 12.
Do not repeat the same stage count in the overview and a milestone. Distinguish the
stage reported by current from the framework's active stage when they differ;
do not infer completion from a stage number. L3 and L4 add no further report facts.

## Workflow

The [report template](../templates/progress-report.template.md) illustrates the
content structure. Include up to three items per section and omit empty sections
and inapplicable evidence blocks; the template does not prescribe a page layout.

1. **Extract the reporting points.** Read `current.milestone.description`,
   `current.barriers.description`, and `current.next_steps.description`.
   Identify the distinct achievements, conclusions, problems, and actions.
   Group related points and prioritize the main findings, active obstacles, and
   next actions. Determine the minimum evidence needed to understand them;
   summarize secondary detail without changing the meaning.

2. **Read the supporting evidence.** Follow `milestone.evidence_paths` and
   `barriers.evidence_paths` using `read_progress_artifact(path="<relative-path>")`.
   Inspect the frozen files relevant to the reporting points, continuing with
   the returned offset when necessary. Associate each point with the passages,
   code, or results that support or qualify it. Read referenced supporting files
   only when they are available in the bound snapshot. If evidence is missing,
   unreadable, or contradictory, state that limitation rather than treating a
   path or the summary alone as verification.

3. **Extract user-facing evidence.** Select material that explains what was
   achieved or why a problem matters; do not merely list files or copy documents.
   Depending on the available evidence, include:

   - **Implementation:** the few core lines or a short function excerpt that
     demonstrates the mechanism, with an explanation of what it does and why
     it supports the reported point. Quote actual code; mark omissions and do
     not present pseudocode as an implementation. Code existence alone does not
     establish that it ran successfully.
   - **Experiments:** the actual findings and relevant result rows, identifying
     methods, baselines, datasets/settings, metric values and units, and supplied
     uncertainty or preliminary status. Explain what the comparison supports,
     including negative or inconclusive outcomes, rather than reporting only
     completed-run counts.
     Preserve the concrete data needed for result comparisons or iteration
     improvement curves: methods or versions, iteration order, metric values,
     comparison conditions, and verification status. Pass these to L2 in compact
     tables where useful, rather than only qualitative statements such as
     "performance improved". Include only data supported by the frozen evidence.
     Alongside compared methods or versions, include a brief description of
     the method's mechanism or the main change from its predecessor. Read
     declared method notes or version-registry metadata when needed to obtain
     these supported descriptions. Preserve them with the corresponding result
     for downstream chart annotations; a performance rank or evaluation-status
     note alone does not explain the method. If the declared evidence contains
     no description, acknowledge that gap rather than inventing one.
   - **Research and writing:** concrete literature findings, method rationale,
     argument/evidence relationships, or review findings and revisions. Explain
     their relevance instead of substituting document titles for conclusions.
   - **Barriers:** the relevant error excerpt, failed check, missing comparison,
     or stated limitation, together with its recorded impact and dependencies.

4. **Write the complete Markdown report.** Use the following sections where
   applicable; omit empty sections rather than adding headings or placeholders:

   - **Run overview:** a compact opening summary of the supplied progress and
     runtime metadata, without repeating these facts in the sections below.
   - **Milestone:** 0–3 key achievements or conclusions, explaining what
     was done or learned, why it matters, and the supporting evidence above.
   - **Barriers:** 0–3 key obstacles or limitations, their evidence,
     affected work, and any recorded conditions for resolving them.
   - **Next steps:** 0–3 priority actions in their intended order, explaining
     their purpose and documented dependencies, including which barrier or
     unfinished objective they address. Use the same frozen evidence where
     relevant; do not invent a separate `next_steps.evidence_paths` field or
     expand the research plan with new tasks.

   Give each point a short description and compact supporting evidence so L3
   can design it without reconstructing the finding. Use brief bullets, a few
   core code lines, or selected result rows; keep table cells to short phrases
   or values, with units and necessary qualifiers. Avoid extended explanations
   and repeated evidence. Do not prescribe the final page layout.

5. **Make the evidence traceable.** Attach a readable source label and the
   original workspace-relative path to each excerpt or finding. Add a section
   heading, function name, result identifier, or verified line range when useful.
   Group repeated citations into a compact evidence list while keeping the
   claim-to-source relationship clear. Include a user-facing document link only
   when an actual supported link is supplied; otherwise retain the relative path
   as a source reference for L3/L4. Do not invent URLs, expose internal snapshot
   paths, or imply that an ordinary path is a working link to a frozen document.

6. **Output the report.** Present the complete Markdown report in the
   conversation using the structure above.

## Additional Guidance

- Preserve source meaning and evidence paths, including supplied values, units,
  uncertainty, and preliminary status.
- Explain missing evidence for reported points instead of inventing findings,
  status labels, or tasks. An absent section does not require a "none" statement.
- Distinguish supporting explanation from the unchanged current summary.
- When a category has more than three candidate points, combine closely related
  ones or select the most important; retain material caveats and dependencies.

## Handoff

Return the complete report text to the active `iai-l2-research-progress`
procedure, which selects the awareness gap before handing off to L3.
