# Auto Research

Auto Research turns a research brief into an evidence-backed study and its
deliverables. Copanion investigates literature, formulates the problem, develops
and evaluates methods, and writes from the resulting evidence. It selects the
stages needed for the task and can revisit earlier stages when reviews identify
missing evidence or an issue that needs repair.

The design follows three principles: **Self-Improvement**, **Auditability**, and
**Human Agency**. Five capabilities put them into practice: PIME for method
evolution, evidence registration and validation, Generative-UI Reports, proactive
and reactive human steering, and budget-aware execution.

## Start a study

Install Copanion using the [quick-start guide](../../QUICKSTART.md). Start a fresh
terminal session, or create a new conversation in the WebUI:

```bash
copanion chat --new-session
```

Describe the task in the conversation. For example:

> Use auto-research to investigate [research question]. The starting code is
> [repository, branch, and commit], and the data is at [location]. Preserve
> [task, data splits, and evaluation protocol]. Compare against [baseline] using
> [metrics]. Use [available compute and resource constraints]. Deliver the
> implementation, experimental analysis, and a paper draft.

Include the information you already have:

| Input | Useful details |
| --- | --- |
| Research objective | The question, desired improvement, or scope of a literature study. |
| Starting materials | Papers, repository URLs and revisions, datasets, and existing artifacts. |
| Evaluation | The task, splits, metrics, baseline, and conditions that must remain comparable. |
| Resources | Available machines, assigned GPUs, dependencies, and any time or cost limits. |
| Deliverables | Code, results, figures, a survey, a manuscript, or another requested output. |

The agent can investigate missing research details. Provide access and resource
constraints explicitly so the workflow can plan within them. Request the
workflow in natural language; there is no `--skill` CLI flag.

For a concrete starting point, the [recommendation example](../../examples/recommendation/README.md)
includes pinned baseline code, dataset preparation, evaluation checks, and a
task prompt.

## How the workflow develops

The complete workflow spans three milestones and twelve stages. The task plan
selects the applicable stages rather than requiring every study to run all twelve.

| Milestone | Stages | What they establish |
| --- | --- | --- |
| **M1 · Formulate** | Topic initialization; problem formulation; solution survey; readiness review. | An evaluable research problem, a literature-grounded comparison of existing solutions, and candidate directions. |
| **M2 · Experiment** | Evaluation setup; method optimization; supporting analysis; experimental review. | Reproduced baselines, tested method improvements, supporting studies, and a checked claim–evidence chain. |
| **M3 · Write and deliver** | Paper planning; drafting; paper review; export. | A manuscript grounded in the results, a final PDF, and a self-contained LaTeX source package. |

Stages produce structured records and artifacts for the next stage. Reviews can
request revision and send work back to the responsible stage: for example, an
experimental review may require an additional comparison before writing starts.
A focused survey can select literature and writing stages, while a task with an
established problem can focus on experiments.

Method optimization follows repeated cycles of method design, experiment design,
implementation, execution, and analysis. Comparisons preserve the specified
task and evaluation protocol. Each conclusion should be supported by actual
runs and their recorded results.

## Evidence and exploration

Research records connect methods to their implementation versions, experimental
configurations, data and evaluation settings, logs, metrics, and analysis. When
extending a method, the agent works from its actual code version. The final
selected result requires the prescribed Full evaluation and evidence review;
an intermediate search score is not a substitute for that evaluation.

Structured evidence contracts specify the records required for each artifact
type. Automated validators check required fields and the accessibility of
referenced files. Stage completion also receives an agent-based assessment
against the stage's objectives; structural validation alone does not establish
that a scientific claim is sound.

**Pareto- and Insight-Guided Method Evolution (PIME)** combines Pareto-guided tree
search with insight-guided refinement. The former recommends promising parents
while maintaining diverse alternatives; the latter distills and retrieves
research insights to inform the next method. For ML method optimization, the
workflow can use the embedded `ml-trainer-light` engine. To request it explicitly, add:

> Use the embedded ml-trainer-light engine for method optimization and follow
> its research workflow.

The engine adds four connected capabilities:

- **Research Memory** retrieves relevant findings, mechanisms, and unresolved
  questions from previous experiments. It is rebuilt from the study's evidence
  and distinguishes negative results from engineering failures and untested ideas.
- **Pareto retention** preserves methods with complementary strengths across
  comparable metrics and datasets.
- **UCT recommendations** balance measured performance with opportunities to
  explore less-visited parents. Completed child experiments update exploration
  statistics; retries, cached results, and rescoring do not count as new exploration.
- **Independent stop review** examines the evidence when the agent proposes to
  close Search autonomously. Pareto membership and UCT scores do not decide
  whether the research objective has been met.

The current default parent-selection pool keeps up to **eight eligible measured
versions per comparison group**, using successive Pareto layers and crowding to
retain diverse options. Selection is therefore not restricted to the first
Pareto front. The full history remains recorded even when a version is outside
the active pool. The embedded engine is an optional method-optimization path;
its state and settings belong to the study that uses it.

See the [method-optimization stage](../../skills/research-method-optimization/SKILL.md)
and [embedded engine reference](../../skills/research-method-optimization/scripts/ml-trainer-light/SKILL.md)
for the executable workflow contracts.

## Follow progress and steer the work

### Generative-UI Reports

Copanion can generate interactive reports from registered research summaries
and their supporting evidence. Reports adapt the presentation to the content:
for example, literature comparisons, experimental results, or manuscript progress.
Report generation runs asynchronously so the main research task can continue.

In the WebUI, inspect a report's evidence or ask a follow-up question. Follow-up
analysis uses that report's preserved evidence snapshot, so later experiments do
not replace the basis of the original report. Report feedback carries the
associated research context when it is sent to the ongoing task.

Human steering works in both directions. You can send instructions to redirect
the research; the agent can also request input through interactive forms when
a decision about scope, evidence, or resources needs your judgment.

### Live exploration viewer

When Copanion recognizes a supported experiment workspace, it publishes a
**Research progress** link. The read-only viewer presents method lineage,
performance history, and candidate details alongside the conversation.

- In the WebUI, the viewer is served by the same API server.
- In the CLI, Copanion can start a loopback viewer for the session. A remote
  machine requires forwarding the displayed port to your local machine.
- Viewer assets come from the source checkout. Keep them available when
  launching Copanion from an editable install.

Send new instructions in the conversation to change the research direction or
clarify constraints. See [Live research viewer](live-research-viewer.md) for
supported artifacts, access, and troubleshooting.

### Continue a saved study

To reopen a saved session:

```bash
copanion resume
copanion resume --last
```

Resuming restores saved conversation context. It waits for your next instruction;
it does not automatically restart training jobs. Tell the agent which study to
continue and any changed constraints. See [Context resume](context-resume.md).

## Budget-aware research

State a time budget or deadline in your request when the study has one. Copanion
tracks remaining time and supplies it to subsequent model requests, helping the
agent prioritize experiments, preserve time for validation, and prepare the final
report. As the deadline approaches, runtime guidance directs the work toward
completion and records unresolved items alongside verified results.

You can revise the budget through a new instruction. Without an explicit time
constraint, this time-awareness service stays inactive. See
[Time awareness](../design/time-awareness.md) for runtime behavior.

## Find the study artifacts

Each study has a task workspace. Its main records and problem-local artifacts
are organized as follows; directories are populated as the selected stages run:

```text
<workspace>/
├── user/initial_instruction.md
├── workflow_plan.json
├── problems.json
└── problems/<problem_id>/
    ├── idea/
    ├── code/
    ├── data/
    ├── experiments/
    ├── runs/
    ├── paper/
    └── deliverables/
```

Keep the workspace with its code and results when continuing or sharing a study.
The final delivery identifies the produced artifacts and the evidence supporting
the conclusions.

PDF export requires Tectonic or the TeX toolchain configured for the study.
Keep the paper's supporting sources, bibliography, and figures together when
moving the LaTeX package to another machine.

## Related guides

- [Recommendation study reproduction](../../examples/recommendation/README.md)
- [Memory and experience](memory-and-experience.md)
- [Skills and custom workflows](skills.md)
- [Auto Research stage reference](../../skills/auto-research/SKILL.md)
