# Steering publication contract

Inspect the shared shell with
`run_skill_script(script_name="load_steering_template")`.
The host assembles its HTML/CSS/JS when render_html_widget is called.
Do not copy the shell into the payload or reconstruct its components.

## Model-authored fields

- `title` and `display.summary` supply the header title and summary.
- Optional `text` accepts `content_title`, `feedback_title`, `feedback_label`,
  `feedback_placeholder`, `submit_label` and `dismiss_label`. Each is plain
  text, at most 500 characters; omitted fields use template defaults.
  Wording may vary with the task without changing component styling.
- `html` contains only middle-content elements. Do not include html/head/body,
  form/footer, the #iai-steering-fields wrapper, reserved iai-steering-* IDs,
  or another header/feedback panel. Content buttons use type="button".
- `css` styles middle content only; the host wraps it in
  `@scope (#iai-steering-fields)`. Do not close that scope, use global
  directives, inline styles or redefine the shared theme. Inspect the loaded
  template CSS and reuse its actual theme variables; do not guess names or
  add fixed-color fallbacks. Apply them to content backgrounds, text, borders
  and selection states. Inspect the template's checked, hover and focus styles:
  prefer its green accent border and subtle tinted background for selected
  options, with a visible radio/check mark. Keep hover quieter than selection
  and retain the template's focus ring. Apply the same states consistently
  across peer controls; avoid unrelated highlight colors, bright outlines or
  large saturated fills. Check state contrast in both themes.
  Do not use system prefers-color-scheme for app themes.
  Verify light → dark → light in the app with the system theme unchanged.
  Match the template's rounded cards, spacing and subdued borders; automatic
  color correction is a fallback, not the design mechanism.
- `js` initializes content and calls
  `window.configureSteering({collectValues, validateValues})`. Do not submit
  shell JS, implement Submit/Dismiss, override callbacks or alter host elements.

Scope preview questions are illustrative, not fixed fields. Generate the form
from the actual proposal, unresolved questions and L3 contract. Adapt middle
components and grouping to the content; do not duplicate shell decoration.

## Bindings

Read supplied data from window.widgetDisplay and collect the user's choices
as a JSON object. expected_return describes intended fields, not a submission
gate. Do not reject or coerce values solely because their keys or JSON types
differ from its examples. Preserve the submitted values for L2 to interpret.
validateValues returns an inline error string or an empty string.
The host also accepts {ok, errors} results for compatibility.

Generate actual inputs in html, not just descriptions. If html contains no
inputs in a structured_form, the host renders supported controls (radio, checkbox_group, select,
textarea, text, number, checkbox) from their name/id, label, options and defaults.
window.collectFormValues() reads named content inputs, including arrays for
checkbox groups. Do not leave required choices only in explanatory text.

The host sends the shared feedback textarea verbatim as envelope freeform_note.
If L3 declares revision_request or notes, read
document.getElementById('iai-steering-feedback').value for that field.
Do not add a duplicate generic notes input. No decision is sent before Submit.

## Literature

Create an empty content container and initialize:
`const review = window.mountSteeringPaperReview(container, window.widgetDisplay.papers || [])`.
The host supplies this component. It shows one paper, Keep/Drop/Unchanged,
navigation below the card (Previous left, position center, Next right), and counts.
Reuse it rather than rewriting navigation. Choices persist across cards.
review.getSelections() returns a Map of Paper ID to keep/drop/unchanged;
map this to declared return arrays, omitting unchanged IDs. Dropped papers
remain accessible. Preserve supplied title, relevance, evidence_role, rationale,
reading_status and selection defaults; do not invent papers or reading claims.
Do not add a Decision dropdown. Submit confirms the selection (decision: approve
when declared); explain its meaning in the summary. Dismiss never approves.

## Evidence and review

Use display.warnings for supplied limitations and display.evidence for
{label, reference, note?} records. The host's Evidence disclosure shows source
metadata, not file contents. Omit absent sources and preserve reading limits.

Check content coverage, responsive layout and both app themes, including theme
switches with an unchanged system theme. Verify generated wording names actual
controls and preserve the user’s selected values. A written contract or loaded
template is not a displayed widget; wait for the actual tool response.
