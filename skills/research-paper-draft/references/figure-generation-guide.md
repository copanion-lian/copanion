# Figure Generation with `text2image`

Use `text2image` for conceptual figures such as method diagrams and motivation illustrations.
Use plotting code for measured results.

**Information-rich scientific figures:** Follow the presentation practices of high-quality
reference papers. Aim for technically faithful, information-rich figures that explain the
complete intended mechanism, not minimal illustrations. Preserve essential components,
relationships, branches, and execution paths. Improve readability through grouping, alignment,
layout, visual hierarchy, and concise labels rather than removing substantive information. A
visually simple figure is not necessarily a better scientific figure.

**Reference-informed visual design:** Use the relevant reference-paper figures and learning
notes to guide the information density, layout, grouping, and level of technical detail. Adapt
these presentation practices to our method rather than copying reference content or defaulting
to generic minimalist diagrams.

## Generate a figure from the current paper

Compile the chapters already written into `problems/<problem_id>/paper/main.pdf` and
attach that PDF directly. No finished manuscript, separate stripped-down PDF, reference image,
or detailed drawing prompt is needed. Let the tool derive the figure's content and layout from
the paper.

Call `text2image` once with a short request and the current PDF to generate one figure. Normally
omit `size` (defaults to `auto`).

```json
{
  "prompt": "Generate a method overview figure based on the attached paper. Use fonts commonly used in academic paper figures. Do not add an overall method title; module headings are allowed. Show only the method; do not include experimental results, evidence summaries, or conclusions.",
  "attachments": ["problems/<problem_id>/paper/main.pdf"],
  "action": "generate",
  "output_dir": "problems/<problem_id>/paper/figures",
  "filename": "method_overview"
}
```

Prompt examples:

- **Method overview:**
  `Generate a method overview figure based on the attached paper. Use fonts commonly used in academic paper figures. Do not add an overall method title; module headings are allowed. Show only the method; do not include experimental results, evidence summaries, or conclusions.`
- **Motivation:**
  `Generate a motivation figure based on the attached paper. Use fonts commonly used in academic paper figures. Show only the motivation; do not include experimental results, evidence summaries, or conclusions.`

## Revise a figure by regenerating it

Keep every generated version as a candidate. You may revise or regenerate as needed; a new
version does not automatically replace the current best candidate.

Do not use Python/PIL or other drawing tools to paint over, redraw, relabel, or composite
parts of a generated image. If its content needs revision, regenerate the complete figure.
Do not use the image-edit interface or `action: "edit"`. When regenerating, specify the
concrete defects, revision goals, and scientific
content and effective visual structure to preserve in a complete generation prompt. Attach the current paper PDF as
the factual source and call `text2image` with `action: "generate"`. You may draw on the previous
image's structure and layout, but describe those choices in natural language in the prompt
rather than attaching the previous image as a visual reference.

## Select the final candidate before LaTeX integration

**Before inserting or replacing a generated figure in LaTeX, visually compare all generated
versions side by side and explicitly select one.** This also applies after review-driven
revisions. Among factually correct candidates, prioritize **visual appeal, information
richness, and overall composition**: polished visual design, rich content elements and visual
detail, and coherent arrangement and hierarchy.

**Do not select overly sparse, bare-looking versions.** Generation is unreliable: a later
version may fix a minor issue while losing many content elements and visual details. If it
looks substantially emptier and less visually developed, retain the richer, more attractive
earlier candidate. Do not select a content-simplified version because it is "more readable at
half-page size," "simpler," or "less cluttered." Larger text, tidier local layout, or a passed
error check does not justify losing content richness and visual appeal. Apply these same
criteria explicitly in prompts sent to image-comparison tools; do not substitute a readability-
only comparison for the three priorities above.

**Minor non-factual imperfections are acceptable; overall degradation is not.** Keep the
current best candidate unless a new one clearly improves overall quality. Factual errors must
be corrected, but corrected versions must still undergo the same comparison; neither visual
appeal nor a local correction excuses factual errors or substantial overall degradation.

In the existing figure registry's `description`, briefly identify the selected asset and
compared versions, and explain the choice against the three criteria above. Integrate that
asset with its caption and prose reference. Do not default to the latest version or create a
separate selection record.


## Trim outer whitespace without damaging the figure

Before LaTeX integration, remove excessive blank outer margins, especially above and below
the figure. Cropping tools are allowed only for this non-content edit. Preserve the original
asset and save the cropped copy separately; remove only confirmed empty outer space, retain
a small safety margin, and leave all retained pixels unchanged. Do not cut into text, arrows,
borders, shadows, or any other figure elements, or remove intentional spacing between panels.
Visually check the cropped copy against the original for complete content and intact edges
before using it. If the boundary is uncertain, keep more margin. Cropping must not conceal
content already truncated in the source image; that defect requires regeneration.
