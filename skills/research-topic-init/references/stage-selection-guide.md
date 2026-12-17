# Workflow Plan and Stage Selection Guide

Use
[`../templates/workflow_plan.template.json`](../templates/workflow_plan.template.json)
to create `workflow_plan.json` at the workspace root after reading
`user/initial_instruction.md`.

## `workflow_plan.template.json`

**Output:** `workflow_plan.json`

| Field | How to fill it |
|---|---|
| `template` | Remove this field from the completed output. |
| `planned_stages` | Replace the instructional array entry with the exact required canonical stage skill names. Keep `research-topic-init` first, do not duplicate stages, and preserve canonical relative order. |
| `rationale` | Explain why the selected stages are necessary and sufficient. Identify material additions or omissions relative to the corresponding recommended workflow. |

## Stage-selection rules

- Base the plan on `user/initial_instruction.md`.
- Keep `research-topic-init` as the first stage.
- Use only the canonical stages listed below, without duplicates, and preserve
  their relative order.
- Treat the sequences below as recommendations. Select all and only the stages
  needed for the requested output, and explain material additions or omissions
  in `rationale`.
- Do not add completion state such as `completed_stages`; the framework owns
  stage-completion state.

## Recommended empirical workflow

If the task requires a new Method, implementation, experiment execution, or
analysis of newly produced experimental results, the recommended sequence is:

```text
research-topic-init
research-problem-formulation
research-solution-survey
research-readiness-check
research-evaluation-setup
research-method-optimization
research-analysis-experiment
research-experimental-review
research-paper-plan
research-paper-draft
research-paper-review
research-paper-export
```

## Recommended non-empirical workflow

If the requested outcome does not require new implementation, experiment
execution, or newly produced experimental results, the recommended sequence
is:

```text
research-topic-init
research-problem-formulation
research-solution-survey
research-readiness-check
research-paper-plan
research-paper-draft
research-paper-review
research-paper-export
```

## Recommended workflow for a SOTA solution only

If the user only requests a SOTA solution, select all M1 stages and the first
two M2 stages. Evaluation Setup establishes the comparison and baseline results;
Method Optimization develops and verifies the solution using full evaluations.
The recommended sequence is:

```text
research-topic-init
research-problem-formulation
research-solution-survey
research-readiness-check
research-evaluation-setup
research-method-optimization
```

## Recommended workflow without a paper

If the user explicitly states that no paper or manuscript is required, select
only the M1 and M2 skills needed for the requested research and omit all M3
stages. For a SOTA-solution-only task, use the shorter recommendation above.
For other empirical tasks requiring supporting analyses and experimental review,
the recommended sequence is:

```text
research-topic-init
research-problem-formulation
research-solution-survey
research-readiness-check
research-evaluation-setup
research-method-optimization
research-analysis-experiment
research-experimental-review
```

## Output rules

- Remove the top-level `template` field from the completed output.
- Replace every instructional placeholder while preserving valid JSON.
- Keep exactly the `planned_stages` and `rationale` fields
  in the completed file.
- Do not add `completed_stages` or any other workflow execution state.

## Final consistency check

Confirm that:

1. every entry in `planned_stages` is a canonical stage skill name;
2. the stages are unique, begin with `research-topic-init`, and preserve
   canonical order;
3. the selected stages are sufficient for the requested output without
   unnecessary stages;
4. `rationale` explains the selection and any material departure from the
   recommendation; and
5. no instructional placeholder or top-level `template` field remains.
