---
name: iai-l2-research-literature-evidence
description: "Use when: research problem formulation or solution survey needs a human decision about evidence coverage, retained papers, or closest prior work."
requires:
  - iai-l1-core-module
---

# Layer 2 - Research Literature Evidence

## Responsibility and inputs

Diagnose `evidence_shortlist_review_gap` / `review_evidence_shortlist` on
`A->Aug` plus `I->Aug`; only the resumed owner applies `Aug->A`.
Use an explicit `steering_context` with this planner's ID, stable `request_id`,
`owner_skill` (`research-problem-formulation` or `research-solution-survey`),
problem ID, proposed selection, coverage uncertainties and evidence references.

Use the existing problem-local registry
`problems/<problem_id>/idea/literature/paper.json`. Its stable Paper IDs, not
BibTeX keys, identify the displayed papers. Keep source titles, relevance,
evidence roles, reading/access limitations, inclusion/exclusion rationales,
themes, and closest-prior-work rationale when supplied. A registered paper or
downloaded PDF alone is not evidence that the paper was read.

Do not make human review mandatory for ordinary autonomous literature work.
If there is no material decision, return `instruction_ready` to the owner.
Otherwise emit exactly one `gap_open`; the capability match is
`iai-l3-evidence-shortlist-review`. Use Core's transition protocol; L2 does not
design the review surface or render it.

Use Core's canonical sequential `planner_handoff` / `gap_requests`:
`iai_binding.source_nodes: [I]`, `maps_to_edge: I->Aug`, `target_node: Aug`,
an evidence-specific `reason`, `expected_return: {decision: "", keep_paper_ids: [],
drop_paper_ids: [], notes: "", freeform_note: ""}`, `order: 1`,
`depends_on_previous: false`, and `return_to: iai-l1-core-module`.
Carry the displayed paper records, source references, selection defaults,
warnings and request/problem/owner identity in `display_context`. Do not put
L3 names, modality or concrete widgets in the planner handoff.
Declare additional theme or closest-work fields only when collecting them,
with their actual JSON types.

## Return interpretation

Require matching request/planner/owner identity in `steering_return`.
Preserve the original structured values from the return envelope;
do not accept undeclared return keys as approved selection values.
Interpret `approve | revise_selection` only
when explicit; dismissal or ambiguity never means approval. Do not prompt again
automatically after a return.

Use a `literature_selection_contract` with `decision`, `keep_paper_ids`,
`drop_paper_ids`, `must_cover_themes`, `closest_prior_work`, `notes` and
`freeform_note` when supplied. Validate unique, disjoint keep/drop sets drawn
only from displayed IDs in the target problem's registry. Preserve unmentioned
papers and their identities. A proposed closest-prior-work ID must also resolve
to the registry; distinguish a request to investigate a new work from verified
existing evidence. `revise_selection` needs a material selection, theme or note
change. Report invalid/unknown IDs explicitly and leave the disputed change
unapplied rather than guessing another paper.

Dropping a paper changes its use/selection rationale, not its existence: never
delete registry entries, source PDFs, reading notes or provenance. Human approval
does not validate novelty, make incomparable metrics comparable, or replace
Readiness Check. Preserve contrary evidence and actual access limitations.

## Handoff

On any return emit the canonical `planner_decision: instruction_ready` with
`execution_instruction`, not `gap_requests`. Identify the suspended owner as
the main-model executor, put the selection contract, original structured return and
unresolved limitations in its `parameters`, and include `purpose` and
`return_to: iai-l1-core-module`. Transition to
`iai-l3-research-steering-execution` for validation and restoration, also when
there was no material gap.
Only the restored owner applies validated changes through the existing paper/problem/survey templates
and filling guides. Do not create a second registry, add unsupported fields to
the paper template, or invent an old literature-screen workflow stage.
