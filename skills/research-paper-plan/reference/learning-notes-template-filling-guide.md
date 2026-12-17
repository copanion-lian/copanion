# Learning Notes Template Filling Guide

**Output:** `problems/<problem_id>/paper/learning/notes.md`

Use [the learning-notes template][learning-notes-template].

## 1. Task and Purpose

Learn how high-quality reference papers organize and present their research. Identify the
substantive elements of each section, their arrangement, and how they help readers understand
the work.

Record verified observations and sources in the learning-notes template to establish
evidence-based writing guidance. Preserve the actual practices and differences among references
rather than imposing a fixed manuscript structure.

Study five domain-relevant papers in `learning/domain/` and five target-venue papers in
`learning/venue/`. Verify their identities, versions, relevance, and PDF contents. Identify
recurring writing practices across references without treating isolated examples as universal
standards.

## 2. Progressive Learning

Learning proceeds at two levels: **overall learning during Paper Plan** and **section-level
learning during Paper Draft**.

### 2.1 Paper Plan: Overall Learning

During Paper Plan, complete these parts of `paper/learning/notes.md` using verified references:

- **`## Source Register`:** register all five venue and five domain papers with their identities,
  URLs, local PDF paths, and selection reasons.
- **`## Overall`:** record section structure, order, key content elements, and explanatory
  functions, including how motivation, methodology, and evidence form a coherent argument.
- **`## Manuscript Presentation`:** complete its three subsections:
  **`### Length and Space Allocation`** records each venue paper's actual main-text length,
  venue limit, and section allocation;
  **`### Reference Counts`** records every registered paper's bibliography-entry count,
  counting scope, and verified source locations;
  **`### Presentation Practices`** records manuscript-wide organization and functions of
  figures, tables, equations, and algorithms, plus content depth and space utilization.

Use these observations to inform `paper/writing_plan.json`; keep reference facts in the notes
and our manuscript decisions in the plan. Leave `## Section: <section name>` learning tables
and detailed analysis of corresponding paragraphs, equations, and figures to Paper Draft.

### 2.2 Paper Draft: Section-Level Learning

Before drafting each section, study the corresponding sections of the reference papers,
including their headings, prose, figures, tables, equations, algorithms, and captions.

Focus on:

- The writing actions used and their sequence.
- What each action communicates and helps readers understand.
- How prose, figures, tables, equations, and algorithms work together.
- How different references fulfill similar functions through different presentation choices.

Record findings under `## Section: <section name>`, using section names from
`paper/writing_plan.json`.

Reuse overall observations and focus on section-specific details rather than repeating the full
manuscript-level analysis.

## 3. What to Learn

Learn both **what the references communicate and how they organize and explain it**.

### 3.1 Overall

During Paper Plan, study the manuscript structure and organizational logic, recording
observations under `## Overall`.

Identify section order, primary functions, and how the sections collectively develop the
argument from research motivation and problem formulation to methodology, evaluation, and
conclusions.

Specifically learn the order of the main text, references, appendix, and checklist (if present)
from the official submission requirements and accepted venue papers. Record verified ordering
rules and reference-paper page locations under `## Overall`. Distinguish submission rules from
camera-ready practice; current submission requirements take precedence when they differ.

Examine how substantive elements are distributed across the manuscript and how prose, figures,
tables, equations, and algorithms support each section's purpose.

### 3.2 Section

During Paper Draft, study how the corresponding reference sections develop their content.

Read headings, prose, equations, figures, tables, and captions to identify **writing actions**,
their sequence, and their reader-facing functions.

For example:

- **Introduction:** Establish the research context, motivate the problem, identify limitations
  of existing approaches, introduce the central idea, and summarize contributions.
- **Method:** Formulate the task, introduce the overall approach, explain key components and
  their relationships, and describe mechanisms through equations and algorithms.
- **Experiments:** Introduce the evaluation setup, present main comparisons, analyze ablations
  and further experiments, and interpret the supported findings.

Record observed actions, functions, and sources in the corresponding section tables.

Learn from what the references actually contain rather than assuming a uniform structure across
papers.

## 4. Learning Scientific Presentation Practices

Learn how reference papers communicate research through **prose, figures, tables, mathematical
equations, and algorithms**, and how these forms complement one another to explain problems,
methods, and experimental findings.

Pay particular attention to how strong reference papers use motivation figures, method
overviews, and experimental visualizations to make complex ideas and empirical findings
immediately interpretable. Learn the distinct explanatory benefits of these figures, even when
similar information also appears in prose or tables.

### 4.1 Visual Presentation in Introduction

Study how references use figures to illustrate research problems, motivations, limitations of
existing approaches, and central ideas.

Pay particular attention to how motivation, problem, and idea figures complement the prose and
help readers quickly understand the problem's importance and the proposed approach.

Examine whether references use one integrated figure or multiple figures serving distinct
explanatory functions, and why these arrangements are effective.

### 4.2 Visual Presentation in Method

Study how overview figures, architecture diagrams, and flowcharts explain the complete method,
its components and relationships, and its data or execution flow.

Examine how method overview figures establish a holistic understanding, while additional
diagrams clarify key mechanisms and implementation details.

Learn how these figures relate to one another and complement prose and equations to explain the
method from overall design to implementation.

### 4.3 Mathematical Formulations

Study how references use equations to formalize problems, define key mechanisms, establish
component relationships, and express objectives or computational procedures.

Focus on notation introduction, equation sequencing, necessary derivations, and accompanying
explanations, including how multiple equations build a coherent technical argument.

Examine how references balance mathematical rigor with readability and connect equations to
prose, figures, and algorithms.

### 4.4 Figures and Tables in Experiments

Study how references select figures and tables according to experimental objectives and results,
including main comparisons, ablations, performance trends, and further analyses.

Examine how results are organized and how visual representations highlight comparisons, reveal
patterns, and support experimental conclusions.

Learn how prose introduces and interprets results, and how mathematical definitions or
statistical metrics support the analysis.

### 4.5 Functions and Organization of Scientific Elements

For important figures, tables, equations, and algorithms, record their **locations, counts,
arrangement, content, and reader-facing functions**.

Examine how these elements relate to the surrounding prose and complement one another to form a
clear, coherent scientific argument.

Identify recurring presentation practices across references while preserving meaningful
differences.

**Prioritize substantive functions and organization over exact counts or formats.** Counts and
distributions provide presentation context, not mandatory writing requirements.

## 5. Manuscript Length and Content Allocation

Learn how references organize and allocate content within page limits, **particularly the actual
main-text lengths of accepted target-venue papers and how fully they use the available space**.

Focus on:

- **Main-text length:** Measure the actual main-text page counts of venue references and compare
  them with the venue's maximum permitted length to understand typical space utilization.
- **Section allocation:** Record each venue paper's actual Introduction, Related Work, Method,
  Experimental Setup, Results/Analysis, and Conclusion lengths in `Length and Space Allocation`.
  Preserve actual section names and combined sections rather than inventing separate lengths.
  Measure longer sections in approximate PDF pages to one decimal place; for short sections
  such as Conclusion, visible PDF body-text lines are suitable. Cite page/column locations,
  state whether page estimates include figures and tables, and exclude headers and footers
  from text-line counts. Do not use LaTeX source lines or raw extracted-text line counts.
- **Content depth:** Learn how references sufficiently develop background, methodological
  details, mathematical formulations, and experimental analyses without leaving important
  explanations underdeveloped.
- **Space utilization:** Examine how figures, tables, equations, and other substantive elements
  contribute to complete and effective presentation within the available space.

Record the distribution of main-text lengths, how closely accepted papers approach the page
limit, and the substantive content supporting their length. Identify representative practices
for allocating and using manuscript space.

Learn not only how references comply with page limits, but also how they **make effective use of
the permitted space** through complete motivation, sufficient methodological explanation,
appropriate mathematical formulations, meaningful visualizations, and thorough experimental
analysis.

**Venue page and word limits are binding submission requirements; observed reference lengths and
allocations are learning evidence.** Keep them distinct and avoid treating unnecessary text or
figures as a means of filling pages.

## 6. How to Fill the Learning Tables

Follow the learning-notes template and record only verified observations.

### 6.1 Source Register

Under `## Source register`, record each paper's:

- Reference ID.
- Title.
- Source URL.
- Local PDF path.
- Selection rationale.

Use `V1`–`V5` for venue references and `D1`–`D5` for domain references.

Verify all source information against the original PDFs.

### 6.2 Overall and Section Tables

Use the template's three-column structure:

| Field | How to Fill |
|---|---|
| `Element` | In `Overall`, name a manuscript section. In section tables, describe an observed writing action, such as motivating a problem, presenting a method overview, defining equations, or interpreting experimental results. |
| `Function` | Explain what the element communicates and how it helps readers understand the research. |
| `Sources` | Cite reference IDs and verified section, figure, table, equation, or page locations. |

Arrange `Overall` rows in manuscript section order and section-table rows in the order writing
actions appear.

Each row should represent a meaningful writing action, which may correspond to a paragraph
group, subsection, figure, table, equation group, or algorithm.

Combine observations sharing the same function and separate actions serving different functions.

Template rows are examples, not assumed reference facts. Replace or adjust them based on the
actual papers.

### 6.3 Counts and Local Organization

During Paper Plan, fill `### Reference Counts` under `## Manuscript Presentation`, with one row
for every paper in `## Source Register`, as part of the outputs listed in Section 2.1.
Count bibliography entries once each, rather than in-text citation occurrences;
record whether appendix or supplementary bibliographies are included, and cite the verified
bibliography pages or locations. Reference counts establish the citation scale for overall
drafting and review: our distinct cited-work count must be close to the learned papers' counts,
without a narrow-scope exemption.

Record local quantities when they clarify how references present their content. For example:

- Whether an Introduction uses one integrated motivation figure or multiple figures with
  distinct functions.
- How a Method combines overview diagrams, component figures, and key equations.
- How Experiments organize main results, ablations, and further analyses.
- How sections allocate space and arrange substantive elements.

For `Figures: count and purpose`, record each reference's section-level figure count, figure
IDs/pages, arrangement, and explanatory functions.

For important tables, equations, and algorithms, record their locations, organization, and
purposes.

**Section-local counts and proportions are descriptive context, not strict matching
requirements. Bibliography totals establish the citation scale for overall drafting and
review: our distinct cited-work count must be close to the learned reference-paper counts.**

Do not infer that an element is absent without verifying the original reference.

## 7. Evidence and Learning Boundaries

Learning notes must document verifiable reference-paper facts rather than unsupported writing
prescriptions.

Follow these principles:

- **Traceable evidence:** Support important observations with specific references and locations.
- **Representative patterns:** Identify recurring practices across papers without generalizing
  isolated examples.
- **Preserved differences:** Record meaningful structural and presentation differences rather
  than forcing uniformity.
- **Functional emphasis:** Prioritize what each element helps readers understand over its count
  or surface form.
- **Separation of facts and decisions:** Preserve reference observations without treating them
  as fixed decisions for our manuscript.
- **No fabrication:** Report insufficient evidence as an unresolved limitation. Correct
  reference facts only after checking the original PDF.

The resulting Learning Notes should provide an **evidence-based, traceable, and reusable
checklist of academic writing practices**, covering manuscript organization, visual
communication, mathematical formulation, experimental presentation, and content allocation.

[learning-notes-template]: ../templates/learning-notes.template.md
