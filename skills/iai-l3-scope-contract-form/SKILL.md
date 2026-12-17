---
name: iai-l3-scope-contract-form
description: "Use when: realizing a topic_scope_confirmation_gap as a bounded research scope confirmation."
requires:
  - iai-l1-core-module
---

# Layer 3 - Scope Contract Form

Require planner `research-topic-scope`, gap `topic_scope_confirmation_gap`,
goal `confirm_research_scope`, and the original steering request identity.
Output Core's complete semantic `widget_contract`, not HTML or artifact edits.
Use `widget_id: request_id`, `widget_type: structured_form`,
`surface: conversation_widget`, and L2's structured `expected_return`,
`iai.state_update_target: research_scope_contract`,
`merge_strategy: validated_explicit_scope_changes_only` and
`next_planner_action: validate_scope_return`. Copy the original gap/goal and
IAI binding. Define `display`, `controls`, every `presentation.profile` field,
and both false safety flags; a transition message alone is not the contract.

1. Display the proposed scope, deliverable and known constraints faithfully.
   Include supplied warnings and distinguish proposed defaults from confirmed
   choices. Do not fabricate venue, language or compute settings.
2. Ask only unresolved questions. Use the decisions declared by L2 and explain
   any required revision note; Dismiss is the shared footer action. Guidance
   must name actual visible controls; omit generic scope-change instructions.
3. Keep `request_id`, `planner_id`, `owner_skill`, proposed values and original
   evidence references. Declare expected scope fields from L2 unchanged.
   Use numeric examples for numeric fields (e.g. compute_budget_hours: 0).
   Field-name or example-type mismatches must not block the user’s submission.
   Provide a decision selector and editable controls for the requested fields,
   including a concrete revision note. Declare field names, JSON types,
   labels, available choices and supplied defaults in `controls`. Do not
   reduce the form to a question and a free-text chat reply.
4. Declare `interaction_mode: blocking`, `transport: render_html_widget`,
   `return_to: iai-l1-core-module`, and hand the contract to
   `iai-l4-auto-research-steering-renderer`.

Use the interactive widget transport on the primary agent. Never use the
non-blocking progress report shell as an approval form or claim that a form was
displayed when only text was produced. Use Core's helper transition protocol.

## Presentation contract

Read [steering-presentation](references/steering-presentation.md) with
`get_skill_reference(reference_name="steering-presentation")`.
Set `presentation.template: steering-shell-v1`. Preserve the template's header
and footer components, layout and styling; generate their task-specific wording. L4 inspects the template and submits middle content; the host assembles the shell.

**The template/preview's middle content is illustrative, not a fixed scope
form. Generate the steering questions, controls and grouping from the actual
research proposal, unresolved decisions and L2 fields. Do not copy example
questions or reduce the form to the preview's generic approve/revise cards.**
The middle layout and component styling may change to suit the content, while
matching the header/footer's typography, green palette, spacing and decoration.

Build every `presentation.profile` field for this task: use
`archetype: form_workspace`, describe the actual content hierarchy, interactions,
responsive grouping and distinguishing features. Do not impose publication,
resource or budget groups unless requested by L2. Keep supplied defaults,
warnings and confirmed values distinguishable; declare stable control IDs,
labels, JSON types, choices and defaults. Preserve L2's return schema and
validation, including concrete revision notes and nonnegative budgets where
declared. This layer outputs semantics, not HTML/CSS/JS.

Populate profile keys: `archetype`, `summary`, `content` (primary, secondary,
supporting), `interaction` (primary_mode, controls, feedback), `appearance`
(layout, wide_screen, narrow_screen, grouping, visual_character), and
`signature_features`. Use task-specific values.

Match middle-content styling to the shared template. Prefer rounded rectangular
cards, fields and option groups over sharp corners; reuse its border radii,
green accents, typography and spacing.

Hand the contract to iai-l4-auto-research-steering-renderer; do not call
render_html_widget directly from L3. The host supplies the template shell.
L4 submits middle content and header/footer wording fields, not full-page HTML.
Describe the actual title, summary and optional feedback wording in the
contract; these change text, not the host's component design.

Require readable middle content in both app themes, including card/option/input
backgrounds, text, borders and selection states. Use shared theme tokens; do not
assume a white canvas or that the system theme matches the app theme.

Match content surfaces, subdued borders and selected states to the template as
a coherent design. Prefer the template's green accent border and subtle tint
for selected options; keep hover and focus visually consistent, with visible
selection marks in both themes. Avoid unrelated highlight colors and bright
outlines. Use the loaded template's border styling.
Do not rely on automatic color correction to produce the intended appearance.
