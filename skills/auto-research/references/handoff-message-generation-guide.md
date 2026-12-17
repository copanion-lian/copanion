# Handoff Message Generation Guide

Before leaving a stage, choose the decision and target using its Stage Routing
and `<workspace>/workflow_plan.json`. Use
[`../templates/handoff-message.template.json`](../templates/handoff-message.template.json)
for field definitions; no separate handoff JSON response is required.
Submit the decision before completion checks, following the sequence below.

For M1 handoffs, identify the current problem ID and its registered artifact
paths in `reason`, so the receiving stage works on the same problem. Do not
infer the current problem from array order or review status. For replacement,
identify the predecessor and explain that Problem Formulation must allocate
a new ID while preserving its history.

## `handoff-message.template.json`

**Usage:** field reference for handoff arguments; no message or file is required.

| Field | How to fill it |
|---|---|
| `template` | Remove this field from the completed message. |
| `current_stage` | Use the exact canonical skill name of the active stage being left. |
| `decision` | Choose `ACCEPT` or `REFINE` using the active stage's routing guidance. |
| `next_stage` | Choose a target selected in `<workspace>/workflow_plan.json` using the routing guidance and remaining research needs, or `null` to finish the workflow. |
| `reason` | Explain the decision using stage results and relevant artifact paths. State what remains valid, what the next stage must retain or change, and any unresolved completion feedback. |

## Decision rules

- `ACCEPT` means the current stage's result supports normal forward progress.
- `REFINE` means the current stage has identified work owned by an allowed
  target stage that cannot be repaired honestly in the current stage. Method
  iteration and final full verification are handled within Method Optimization.
  Paper Review
  also uses REFINE to return to Draft after completing a chapter when other
  chapters or overall revision remain. Keep that chapter `completed` and its
  review `closed`; this route does not imply that the chapter needs repairs.
- M1 uses only `ACCEPT` and `REFINE`. Readiness decisions of `revise` or
  `discarded` return to an allowed upstream M1 stage through `REFINE`;
  an abandoned problem is preserved and replaced with a new ID.
- M2 repairs use `REFINE` through the active stage's listed routes. Experimental
  Review directs repairs to Evaluation Setup, Method Optimization, or Analysis
  Experiments. Identify affected experiment IDs and acceptance requirements.
- The routing table is a reference for possible transitions. A listed route is
  unavailable in the current run when its target is absent from
  `<workspace>/workflow_plan.json`.

## Exit checks and activation

1. Choose `decision`, `next_stage`, and an evidence-based `reason`. Call
   `deactivate_skill(decision="ACCEPT|REFINE", next_stage="<target>", reason="...")`
   using one actual decision, or `next_stage=null` for terminal ACCEPT.
   Do not activate another stage before the response approves the handoff.
2. For **ACCEPT**, the framework runs the configured Python completion validator,
   then the Agent completion reviewer when configured. Unconfigured checks
   are not required. If checks fail, repair the artifacts and
   retry ACCEPT, or submit an allowed REFINE when the issue belongs to
   another stage. Reaching the retry limit does not approve ACCEPT.
3. For **REFINE**, the framework checks the allowed decision, target, plan,
   and reason without running completion checks. Missing final outputs do not
   block a valid return to the responsible stage. The exiting stage is not
   marked completed. Preserve evidence and explain what remains unfinished.
4. Once approved, call `activate_skill(skill_name="<target>")` directly, or
   `activate_skill(skill_name=null)` for approved terminal ACCEPT.
5. Activation compares its target with the approved `deactivate_skill.next_stage`.
   The first mismatch prompts the agent to check and submit activation again.
   A second submission may use a different target, but the original decision's
   route rules, workflow plan, and other activation checks still apply.
   A new deactivation submission resets this warning. To change the decision
   or reason, submit a revised handoff through `deactivate_skill`.

Do not write a handoff file or generate an intermediate handoff message.
`deactivate_skill` receives the three fields as separate tool arguments.
An approved ACCEPT marks the stage completed only
when activation succeeds or the workflow finishes.
