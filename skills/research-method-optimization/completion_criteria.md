# Method Optimization Completion Criteria

Review the proposed method and its iteration history in the current main experiment, focusing on
method design, optimization progress, experimental results, and the selected final version.
Independently assess whether optimization can conclude based on actual improvements, exploration
quality, and the user-specified time budget, rather than relying on the working agent's
completion claims.

This review assesses method design, experimental validity, performance improvement, and
optimization sufficiency, not evidence registration format or workflow status. Read run records,
configurations, code, and raw artifacts to verify specific scientific facts, but do not reject
solely for field placement, registration format, or an experiment's pending-acceptance `active`
status. If missing or contradictory evidence prevents result verification, identify the specific
unverifiable facts and evidence needed. Reuse verified facts when relevant content has not
changed; do not repeat a complete evidence registration check.

- **Result completeness:** Verify that the selected method has completed the required full
  evaluation, covering all datasets, assigned metrics, and independent repetitions under
  settings comparable to the baselines. Iteration, smoke, or partial evaluations cannot
  establish final success, and favorable results from different method versions must not be
  combined.
  Confirm that the final selected version retains complete inference results and model parameters
  (if applicable), clearly associated with the method version and run actually evaluated to
  support verification and reproduction. Check that the artifacts are genuine, usable, and
  correctly associated, not whether they occupy particular fields or follow a specific format;
  programmatic validation handles those structural requirements.

- **Performance improvement:** Assess the selected version's gains over the strongest baseline
  for each dataset and metric, considering improvement magnitude, consistency across evaluation
  conditions, variability across independent repetitions, and task characteristics. Identify
  marginal gains potentially attributable to random variation and weak comparisons obscured by
  aggregate improvements. Slightly outperforming all baselines does not establish sufficient
  optimization. Require further validation or optimization when improvements lack reliable
  support.

- **Iteration quality:** Examine whether successive versions meaningfully addressed observed
  performance issues, including weak evaluation conditions, trade-offs between historical
  versions, and potential improvement mechanisms. Numerical superiority over all baselines does
  not independently justify stopping. Identify premature stopping, limited local parameter
  tuning, or insufficient exploration of promising methodological directions. Do not judge
  exploration quality solely by the number of versions.

- **Remaining opportunities:** Independently identify worthwhile optimization directions based
  on experimental results, historical versions, implementation details, relevant research, and
  the remaining time budget. Do not accept the working agent's claim that no opportunities
  remain without independent assessment. If a direction has a plausible mechanism, potential
  value, and can be evaluated within the remaining budget, require further optimization and
  specify the proposed change, supporting evidence, expected mechanism, and evaluation plan.
  Previously identified opportunities must be tested or dismissed with concrete evidence, not
  unsupported assertions. Do not require experiments that exceed the budget or lack sufficient
  justification or expected value.

**Completion decision:** Assess completion based on full evaluation results, improvement
reliability, iteration quality, remaining opportunities, and the user-specified time budget.
When the budget permits, continue testing promising directions rather than stopping merely
because all baselines have been surpassed. If the budget is exhausted or insufficient for
further worthwhile experiments, ACCEPT may be approved based on the exploration performed,
provided unmet goals and result limitations are explicitly disclosed. For failed checks, provide
the main agent with specific issues, supporting experimental evidence, and actionable
recommendations feasible within the remaining budget.
