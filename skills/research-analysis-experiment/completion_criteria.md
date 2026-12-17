# Analysis Experiments Completion Criteria

Review the supporting experiments and their actual results for the current problem,
focusing on design, actual execution, conclusion reliability, and experimental sufficiency.
Independently assess quality and further research needs against the research claims, user
requirements, current deliverable scope, and overall research budget; do not simply accept
the working agent's completion claims.

## Review Responsibilities and Evidence Use

This review assesses scientific quality and experimental sufficiency, not registration format
or workflow status. Programmatic validation handles contract fields/container structure and supplied local
paths; do not repeat those checks here.

Read designs, run configurations, code, metrics, and raw artifacts as needed to verify specific
scientific facts. Consult evidence relevant to the question under review. Reuse verified facts
when the relevant content has not changed; do not repeat a complete file inventory.

Experiments submitted for ACCEPT remain `active` until approval. This is a normal pending-review
state, not evidence that execution is unfinished. Do not reject them because they are not yet
marked `completed`.

If missing or contradictory evidence prevents judging experimental validity or conclusion
reliability, identify the specific unverifiable facts and evidence needed, rather than broadly
requesting "better evidence registration." Historical failures, superseded experiments, and
studies outside the current deliverable scope block acceptance only when their problems affect
current conclusions.

## Review Criteria

- **Experimental design:** Assess whether each experiment answers a clear, valuable research
  question. Check for missing necessary methods, baselines, or controls; appropriate controlled
  variables; and suitable data, metrics, training and evaluation settings, and independent
  repetitions. For ablations and mechanism studies, verify that the manipulated factors
  distinguish the intended explanation from competing explanations without confounding that
  makes results difficult to interpret.
- **Execution validity:** Use actual runs and artifacts to judge whether execution followed
  the design and covered the conditions, comparisons, and repetitions needed for the conclusions.
  Verify that the claimed operations were actually performed, rather than merely producing
  related statistics or descriptions. Failed, diagnostic, or incomplete runs cannot serve as
  formal experimental results. Implementation, data, or evaluation errors affecting scientific
  conclusions must be resolved.
- **Result interpretation:** Check whether actual results support the conclusions, accounting
  for uncertainty, consistency across conditions, negative results, and scope of applicability.
  Distinguish observed phenomena from unverified explanations. Do not infer mechanisms directly
  from performance differences or generalize local gains into overall superiority.
- **Experimental sufficiency:** Assess whether the main and supporting experiments provide
  sufficient, complementary evidence for the current research claims and user-requested scope.
  Check for missing key comparisons, component ablations, mechanism tests, sensitivity,
  robustness, or failure analyses, without mechanically requiring every experiment type or
  judging sufficiency by experiment count. For a complete paper, consult experimental sections
  of relevant same-field papers; for a user-limited analysis task, assess the specified scope.
- **Further experimental opportunities:** Independently identify experiments that could
  materially strengthen the research, using existing results, unresolved questions, and relevant
  literature. If a concrete experiment has clear research value and fits the current scope and
  remaining budget, require execution and specify its research question, comparisons or controls,
  measurements, and expected evidential contribution. Distinguish experiments necessary to
  support current conclusions from those that further strengthen the research. Do not require
  redundant, speculative, or low-value work.
- **Evidence synthesis:** Check whether `experiments/analysis_experiments.md` accurately connects
  research claims, experimental results, and supporting evidence, and explains limitations,
  contradictions, and remaining questions. Focus on scientific accuracy and omissions affecting
  interpretation; do not require duplication of existing material that can be clearly cited.

## Budget and Completion Decision

Balance further experimental value against execution cost within the user's overall research
budget and current task scope. Reserve time for downstream work such as Experimental Review
and paper writing only when the task requires it.

Approve ACCEPT when existing experiments are valid, conclusions are supported, evidence meets
the current deliverable scope, and remaining valuable research opportunities have been
reasonably assessed. Finishing the initial plan alone does not establish sufficiency, but the
mere possibility of other experiments does not justify continued rejection.

If necessary or high-value feasible experiments remain, provide concrete recommendations and
require execution. If budget or scope prevents further work, require accurate disclosure of
evidence gaps and narrower conclusions where needed, rather than demanding infeasible work.

## Feedback Requirements

Each rejection item must include:

- The specific scientific issue or unsupported conclusion.
- The relevant evidence examined and its shortcomings.
- The required correction or additional experiment and verifiable acceptance conditions.

On re-review, focus on prior issues and content affected by changes. Do not repeat resolved
issues unaffected by new changes. New issues require new evidence or a clearly identified
omission. Do not ask the working agent to repeat a full file inventory or registration checks.

No separate review document is required. Subsequent Experimental Review remains responsible
for the final assessment of paper-writing readiness.
