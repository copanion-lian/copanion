# Steering presentation

Use `presentation.template: steering-shell-v1`; L4 inspects the template; the host assembles its shell.
Preserve the three-card structure: header, task content, feedback footer.

- Header and footer: retain components, layout, logo and styles; populate text
  only. Use a clear title such as “Confirm the research scope” and a task-specific
  summary. Keep the optional feedback input, Dismiss left of Submit, inline
  errors and bottom status. Do not duplicate the header inside the content.
- Middle: template/preview examples are references only. Generate a scope form
  for the actual proposal and unresolved L2 decisions. Choose suitable controls,
  grouping and responsive layout; adapt styles to the shared typography, green
  palette and spacing. Do not treat example fields or a two-column grid as fixed.
- Preserve declared `controls`, `expected_return`, defaults and validation.
  Selection changes remain drafts until Submit. Add no report progress/actions.

Use `display.warnings` for supplied limitations and `display.evidence` for
`{label, reference, note?}` records. Omit evidence when absent; retain identities
and reading limits. The shared disclosure shows source metadata, not file contents.
Use the footer input for generic notes, returned as envelope `freeform_note`;
map it into `values` only when L2 declares the corresponding field.

Do not add a generic sentence telling users how to change scope, deliverables
or compute budget. Keep descriptions specific to the actual questions.
Any control named in guidance must exist in the form.

L4 supplies header/footer wording through title, display.summary and optional
text fields. It submits only middle content, never a replacement shell.
