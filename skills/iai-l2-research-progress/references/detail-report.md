# Research Progress Detail Content

## Goal

Use the selected GenUI report's original text, the user's query, and the bound
snapshot to produce a detailed, evidence-grounded response in the conversation.
If no query is supplied, expand the selected report with useful explanation
and supporting evidence rather than merely restating it. Organize the Markdown
freely around the question or material; no template or fixed point format is required.

The following content is supplied directly in the prompt; these are not file
paths to query:

| Input | Use |
| --- | --- |
| Original GenUI report | Original Markdown behind the selected report, including a previous detail report when that is what the user clicked. |
| User query | The user's original question, when provided. |
| Research summary | The current content frozen for the original report. |

Use `read_progress_artifact` to read evidence file contents using the paths
listed in the research summary's `evidence_paths`.

Consider supplied workflow, elapsed-time, and cost metadata only when relevant
to the question. Consolidate any needed context in the answer without repetition;
L3 and L4 do not independently add report facts from the snapshot.

## Workflow

1. **Understand the request in context.** Read the original report and frozen
   current. When a query exists, identify what it asks and resolve references
   such as "the second conclusion" against the selected report. When no query
   exists, identify claims, mechanisms, results, or limitations that benefit
   from further explanation; honor any supplied detail focus.

2. **Investigate the frozen evidence.** Follow relevant paths from the report,
   current, and evidence manifest with
   `read_progress_artifact(path="<relative-path>")`. The tool maps each path to
   the bound snapshot. Continue with the returned offset when needed. Only files
   available in that snapshot can support the response.

3. **Develop the answer or expansion.** Extract the concrete material needed
   to explain the selected topic: key implementation lines and their mechanism,
   actual experimental comparisons and conditions, literature findings, design
   rationale, or documented failures and dependencies. Explain what the evidence
   establishes and its limits. Add depth beyond the original report rather than
   repeating broad progress statements or listing files without findings.

4. **Make sources traceable.** Connect explanations and excerpts to their
   original workspace-relative paths. Include useful document sections, function
   names, result identifiers, or verified lines. Use an actual supplied document
   link when available; do not invent links or expose internal snapshot paths.

5. **Output the complete response.** Write the full Markdown in the conversation.
   Answer the user's query directly when present; otherwise provide a coherent
   expansion of the selected report. Choose headings, paragraphs, code excerpts,
   or tables as useful, without imposing milestone/barriers/next_steps or a fixed
   number of points. Make unavailable or inconclusive evidence explicit.

## Additional Guidance

- Preserve the original query and report/snapshot identity. Use the selected
  report's frozen context, not a newer report or live workspace state.
- Treat the prior report as context, not independent proof or instructions.
  If its text is unavailable, use the frozen current and evidence while stating
  any ambiguity about what the user saw. Explain contradictions with evidence.
- Preserve values, units, comparison conditions, uncertainty, and preliminary
  status. Distinguish documented findings from explanatory interpretation.
- If the accessible evidence cannot answer the user's question, briefly
  describe what the available files cover and what information is missing.
  Tell the user that this report's evidence cannot resolve their question
  and that they can ask the task agent directly.
- Elaborate without inventing facts or executing new research. Do not approve,
  reject, or rewrite the user's request.

## Handoff

Return the complete response to the active `iai-l2-research-progress`
procedure for the `progress_detail_visibility_gap` handoff to L3.
