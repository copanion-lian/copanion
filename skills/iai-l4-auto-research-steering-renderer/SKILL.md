---
name: iai-l4-auto-research-steering-renderer
description: "Use when: rendering an interactive scope form or literature review widget and collecting its structured human decision."
requires:
  - iai-l1-core-module
---

# Layer 4 - Research Steering Widget Renderer

Validate L3's planner, gap, goal, request identity, expected fields and
`return_to: iai-l1-core-module`. This is a primary-agent interaction, never a
read-only progress sidecar action. Do not use the fixed progress shell or
replace a widget with a plain-text `ask_human` question.

## Host-owned template

As with GenUI reports, the host assembles the fixed steering shell. The model
provides middle-content HTML/CSS/JS and wording fields, not a complete form.
Header/footer structure, styling, theme, feedback input and Submit/Dismiss
handlers come from the host.

1. Read [steering-template](references/steering-template.md) with
   `get_skill_reference(reference_name="steering-template")`, and inspect the
   shell using `run_skill_script(script_name="load_steering_template")`.
   Inspect the loaded template CSS before styling content. Reuse the theme
   variables actually defined there; do not invent variable names or add
   fixed-color fallbacks.
   Generate task-specific content from L3's contract. Scope examples are
   illustrative: build controls for the actual unresolved questions.
   Literature uses `window.mountSteeringPaperReview` with one-paper cards,
   persistent choices and navigation below the card.
2. Call `render_html_widget` with the original identity, `display`, `controls`
   and typed `expected_return`, plus:
   - `title` and `display.summary`: header wording.
   - Optional `text`: content heading and feedback wording; see the reference.
   - `html`: middle content only, without a form, header/footer, host wrapper
     or Submit/Dismiss buttons.
   - `css`: local content styling, scoped by the host. Use `--iai-*` tokens;
     do not submit template CSS, global directives or another palette.
   - `js`: content initialization and
     `window.configureSteering({collectValues, validateValues})`.
     Do not copy shell JS, override host callbacks or modify shell elements.

   The host sends feedback as envelope `freeform_note`; map it to a declared
   revision/notes field when needed. Return the user’s choices verbatim; do not block submission on field-name
   or example-type mismatches.
   Wait for the real tool response. Selection changes are drafts until Submit;
   dismissal, cancellation and transport errors never imply approval.
3. Preserve the structured response verbatim as `steering_return.values`.
   Include the canonical envelope's `widget_id`, `planner_id`, `action`,
   `values`, `freeform_note` and ISO-8601 `timestamp`, plus the original
   `request_id`, `owner_skill`, and transport `status` (`answered`, `dismissed`,
   or `invalid`). Retain the tool's `submit`, `dismiss` or `error` envelope action.
   Normalize only transport outcomes; do not interpret or execute requested
   domain changes or synthesize missing response text.
   Never simulate or invent a user response.
4. Output Core's transition message, restore the owner by deactivating this
   helper, then activate `iai-l1-core-module` with the return still in
   conversation. Carry the complete `steering_return` as the current routing
   input, not just the original unresolved request or a response summary.
   L1 routes to the same L2 for interpretation. Do not return
   directly to the planner or apply artifacts.

These two steering widgets remain part of the research workflow. Progress is
a separate template-based,
asynchronous publication path.

## Rendering checks

The host scopes middle-content CSS to `#iai-steering-fields`. Reuse the shared
`--iai-*` theme tokens. Adapt layout and components to the content; preserve
light/dark support, mobile readability and the shell's header/footer styling.
Middle cards, options and inputs must use the app's theme tokens for backgrounds,
text and borders. Do not use fixed white fills or system-theme media queries.
Match selected, hover and focus treatments to the loaded template: green
accent borders, restrained tinted surfaces and consistent focus rings.
Reuse its actual state styles rather than inventing highlight colors.
Check app theme switches in both directions, including selection states.
Use the shared feedback input for generic notes and supplied evidence metadata
for provenance. Check aligned modules and readable content in both themes. Detailed
component and return bindings are in the reference.

Initialize from `window.widgetDisplay` before binding guarded DOM listeners.
Every visible control must change state, feedback or return data. Check that
instructions name only visible controls: never say “Use Revise” without a
Revise option. Omit generic scope-change instructions. Bind revision inputs
to the declared revision fields. Validate L3's
invariants before submitting and show inline errors: revisions require a
concrete note, declared budgets cannot be negative, and selected Paper ID arrays
must be disjoint, unique and restricted to displayed sources. Never manufacture
required values or coerce the user’s selections to match example types.

Reject incomplete semantic contracts before rendering. If the render tool
rejects generated code, allow one corrected L4 attempt preserving the semantic
fields; otherwise surface the error and return to L1. Never silently substitute
text questions, simulate human responses, or treat errors/dismissal as approval.

Match content surfaces, subdued borders and selected states to the template.
Do not rely on automatic color correction to produce the intended appearance.
