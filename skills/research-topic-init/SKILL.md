---
name: research-topic-init
description: >
  Preserve the user's original research instruction verbatim and record the
  hardware resources available to downstream research stages, then select and
  record the ordered stages needed to complete the task.
auto_activate: false
parent_skill: auto-research
on_complete: validate_completion.py
completion_evidence:
  - user/initial_instruction.md
  - env/hardware.md
  - workflow_plan.json
---

# Research Topic Initialization

## Goal

Record the user's original request without alteration, inventory the available
hardware resources, and select the stages needed to complete the task.
Downstream stages read the original request and workflow plan directly.

## Inputs

Read the user's original instruction. On re-entry, also read the existing
initialization records when present:

```text
<workspace>/
├── workflow_plan.json                        # previously selected stages
├── user/
│   └── initial_instruction.md                # preserved original instruction
└── env/
    └── hardware.md                           # recorded hardware resources
```

Do not require literature, a proposed research Direction, a Method, or
Experiment artifacts at this stage.

## Workflow

1. **Record the original instruction.**

   - Create `<workspace>/user/` and `<workspace>/env/` under the active workspace.
   - Write the user's original instruction to
     `<workspace>/user/initial_instruction.md` verbatim. Do not add, remove, summarize,
     interpret, normalize, or reorganize any part of it.

2. **Select the required stages and write the workflow plan.**

   - Read the user's original instruction and use
     [references/stage-selection-guide.md](references/stage-selection-guide.md)
     to select the stages needed to complete the task.
   - Copy [templates/workflow_plan.template.json](templates/workflow_plan.template.json)
     to `<workspace>/workflow_plan.json` at the workspace root and fill it by following the
     instructions in the stage selection guide.
   - List each selected stage exactly once and preserve the canonical forward
     order. The workflow plan defines the selected stages and their initial
     execution order; do not encode revisits or loops by repeating stages.
     Route any later refinement or loop through the handoff protocol.

3. **Inspect the hardware.**

   - Use appropriate read-only system probes to inspect the locally available
     CPU, GPU, and memory resources.
   - Write the observed hardware information to `<workspace>/env/hardware.md`. Include GPU
     model, count, and memory when available, together with CPU and system
     memory information relevant to later planning.
   - Mark unavailable or undetectable information explicitly. Do not install
     packages, create an execution environment, or treat installed software as
     part of the hardware inventory.

4. **Review the initialization.**

   - Confirm that the original instruction has been preserved faithfully.
   - Confirm that `<workspace>/env/hardware.md` contains observed resource information
     rather than unsupported assumptions.
   - Confirm that `<workspace>/workflow_plan.json` selects all and only the stages needed
     for the user's requested outcome and explains the selection.

   If a material user decision about scope, deliverables or resource constraints
   remains unresolved, use the optional
   [IAI L1](../iai-l1-core-module/SKILL.md) before applying it.
   Supply the unresolved scope decision in `steering_context` with
   `owner_skill: research-topic-init`, a stable `request_id`, the original
   request, proposed scope, missing decisions, hardware constraints and the
   existing workflow-plan reference. Activate only `iai-l1-core-module`; L1
   selects the appropriate planner. Follow
   its helper transitions. On return, apply only explicit validated choices
   through the existing workflow template and guide; preserve the original
   instruction verbatim. Dismissal is not approval. Do not add a gate when the
   instruction already suffices or require uncreated problem/literature records.

## Progress Reporting

Proactively report when there is meaningful progress (a verified result, important
finding, completed deliverable, or material change of direction), or a material
barrier. A barrier also includes a critical bug that remains unresolved after
sustained attempts, or a prolonged period without meaningful progress. Report
while the issue is still unresolved; do not wait for a round or stage to finish.
Assess stalled work at natural checkpoints, including checks on long-running jobs.
Avoid repeated reports of unchanged routine work or mere skill transitions.

When either condition occurs, read and update `<workspace>/progress/current.json` using the
[template](../auto-research/templates/stage-progress.template.json) and
[filling guide](../auto-research/references/stage-progress-filling-guide.md). If absent, create
it from the template. Combine the previous report with the current round's
results to summarize the research so far, retaining earlier information that
remains accurate. Adjust the emphasis and update relevant sections as needed
to reflect the current stage's progress, findings, and difficulties.

1. **Milestone:** synthesize the important achievements and conclusions across
   the research to date, combining still-relevant earlier results with the
   current stage's new findings. Explain what has been achieved or learned and
   why it matters; do not replace accumulated progress with only this round's
   work. Revise superseded conclusions and update supporting `evidence_paths`.
2. **Barriers:** reassess previously reported difficulties against the latest
   progress. Remove resolved issues, revise those whose impact has changed,
   and add current obstacles with their effects on the research. Retain earlier
   issues only while they remain unresolved, and update their `evidence_paths`.
3. **Next steps:** reconsider earlier planned actions in light of completed
   work, new findings, and current barriers. Remove completed or obsolete steps,
   retain relevant pending work, and describe the actions now needed, including
   their order and dependencies, consistently with stage routing.
4. **Report metadata:** set `stage` to the
   canonical skill name being reported, and update `status` to `in_progress`,
   `blocked`, `completed`, or `failed` according to its current state. Preserve
   the template's field structure.

The primary agent may maintain this record incrementally between reports. Writing
`progress/current.json` alone does not trigger a report. The primary agent decides
when progress or a persistent barrier warrants notifying the user, then calls
`report_progress(milestone="<concise progress or barrier summary>", trigger="milestone")`
for progress, or uses `trigger="barrier"` for a barrier. Save the relevant record and
evidence before invoking the tool. The tool immediately returns confirmation that
the report agent has been scheduled; report generation and publication run in the
background while the primary agent continues its task. A barrier report should state the
impact, attempted fixes, how long progress has stalled when known, and the next
recovery action. Subagents pass findings to the primary agent for registration and
reporting.

## Evidence and Artifact Contract

### Artifact Registration

| Artifact | Format |
|---|---|
| `user/initial_instruction.md` | Preserve the original user instruction verbatim. |
| `env/hardware.md` | Record observed CPU, GPU, and memory resources and unavailable information. |
| `workflow_plan.json` | Use [workflow_plan.template.json](templates/workflow_plan.template.json) and the [stage selection guide](references/stage-selection-guide.md). Select canonical stages once, in order, and explain the selection. |

### Output File Structure

```text
<workspace>/
├── workflow_plan.json                          # OUTPUT: Agent-selected ordered stages
├── user/
│   └── initial_instruction.md                  # OUTPUT: authoritative original user instruction
├── env/
│   └── hardware.md                             # OUTPUT: available hardware
└── progress/
    └── current.json                            # OUTPUT: active progress report for the GUI
```

`<workspace>/user/initial_instruction.md` is the authoritative task contract for every
downstream stage. Do not replace it with a summary or derived instruction file.
`<workspace>/workflow_plan.json` is the authoritative scope and forward order for the
workflow.

## Termination Conditions

Complete this skill only when all of the following hold:

- **Original-instruction fidelity:** `<workspace>/user/initial_instruction.md` preserves
  the user's original request, constraints, preferences, and requested outputs.
- **Hardware grounding:** `<workspace>/env/hardware.md` records the relevant observable
  hardware resources and identifies information that could not be determined.
- **Workflow plan:** `<workspace>/workflow_plan.json` contains the exact ordered stages
  needed for the requested outcome, explains material additions or omissions
  relative to the recommended stage sequence.

Do not complete the stage when the original instruction has been replaced by a
summary or the hardware record is based on assumptions rather than system
observations.

## Stage Routing

Follow `{SKILL_DIR}/../auto-research/references/handoff-message-generation-guide.md`
and use `{SKILL_DIR}/../auto-research/templates/handoff-message.template.json`
to submit `decision`, `next_stage`, and `reason` through `deactivate_skill`.
Only `ACCEPT` is allowed in this stage. After approval, call `activate_skill`
with the approved target, or `null` to finish.

1. **Resolve initialization issues here.** Keep this stage active until the
   original instruction, hardware record, and workflow plan satisfy the
   Termination Conditions. Correct these artifacts before requesting ACCEPT.
2. **Respect the workflow plan.** Read `<workspace>/workflow_plan.json` and
   advance to the next uncompleted selected stage, normally
   `research-problem-formulation`. Use canonical skill names without numeric
   directory prefixes; if no selected stage remains, finish the workflow.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | `next_stage: next uncompleted selected stage` — the original instruction is preserved, hardware information is grounded, and the workflow plan is ready for downstream work. |

## Additional Guidance

- This stage preserves user intent. It may select the necessary workflow stages,
  but it must not reinterpret the task, conduct literature research, formulate
  a new research Direction, design a Method or Experiment, or create Paper
  requirements the user did not request.
