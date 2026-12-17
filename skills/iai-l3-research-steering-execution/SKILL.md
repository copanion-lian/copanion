---
name: iai-l3-research-steering-execution
description: "Use when: an instruction_ready scope or literature handoff needs validation before the suspended research owner resumes."
requires:
  - iai-l1-core-module
---

# Layer 3 - Research Steering Execution

Require a canonical `planner_handoff` from one of the two steering planners
with `planner_decision: instruction_ready`, `execution_instruction` and
`return_to: iai-l1-core-module`, without `gap_requests`.

Validate that the executor is the original suspended owner, its parameters
preserve the request/problem identity and original response when present, and unsupported
or unresolved decisions are explicitly left unapplied. Topic scope may resume
Topic Init or Problem Formulation; literature review may resume Problem
Formulation or Solution Survey. Do not select another workflow stage.
For a no-gap handoff, require an explicit no-decision-needed reason, not a
fabricated human approval.

L3 holds execution authority: release only the validated instruction to the
already-suspended main-model owner. Call `deactivate_skill()` once to restore
that owner and continue there; do not activate a workflow stage, render another
interaction, or mark the owner's work complete. Only the owner writes its
existing templates and artifacts. If validation fails, expose the error and
leave changes unapplied; never turn failure or dismissal into approval.
