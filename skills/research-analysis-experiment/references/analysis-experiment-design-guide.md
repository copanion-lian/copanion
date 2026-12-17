# Analysis Experiment Design Guide

Design supporting experiments around the current method's selected version.
Start from its mechanism, main results, and unresolved claims: determine what
to vary or measure, what to hold constant, and which outcomes would support or
challenge the explanation. Read supporting-experiment sections of relevant
papers in the same field; adapt their controls and protocols to this method.
Cite registered Paper IDs for literature-based choices.

## Choose Experiments That Answer a Question

The following options adapt the earlier Experiment Design guidance. They are
examples, not a mandatory checklist; prioritize material uncertainties and user
requirements within available resources.

| Study | Question and possible design |
|---|---|
| Ablation | Which components contribute to the effect? Remove or replace a component, disable a loss term, or compare component combinations with the selected method. Control consequential differences in training and compute. |
| Mechanism | Does the proposed mechanism explain the effect? Vary a mechanism-relevant factor, measure its predicted intermediate behavior, and compare against a competing explanation. Performance changes alone do not establish a mechanism. |
| Sensitivity | How dependent is the method on its settings? Sweep relevant hyperparameters or operating scales over a justified range, holding other conditions fixed. Distinguish stable regions from narrow favorable settings. |
| Robustness or generalization | When does the method remain effective? Test relevant noise, distribution shifts, domains, model families, or operating conditions with appropriate controls. |
| Efficiency or trade-offs | What does the improvement cost? Measure quality alongside runtime, memory, compute, or data requirements under comparable hardware and budgets. Include end-to-end costs relevant to the claim. |
| Failure analysis or case study | Where and why does the method fail? Analyze meaningful slices, error categories, traces, and representative successes and failures. Use aggregate evidence to establish prevalence; examples illustrate rather than prove general behavior. |
| Evaluation validity, when needed | Could an evaluator or data artifact explain the effect? Check known cases, alternative scoring, annotation reliability, or leakage where relevant. Resolve study-local evaluation defects here; return main-experiment evaluation defects affecting conclusions to Evaluation Setup with evidence and the affected comparisons. Revalidate affected results. |

Use `ablation` for component-isolation studies and `analysis` for other
supporting studies. A primary performance comparison belongs to the main
experiment; missing main comparisons or changes to the main method return to
Method Optimization.

## Define the Controlled Comparison

- Fix the current method version and identify the reference condition. Record
  changed factors and suitable controls; use combinations when interactions
  are the question. Preserve the selected main method while testing variants.
- Choose methods, datasets, and measurements for the analysis question, using
  relevant papers' designs as references. Supporting studies need not cover
  every main-experiment dataset or reuse its performance metrics: choose relevant
  datasets, sample subsets, or controlled inputs, and introduce statistical
  measures or mechanism-specific diagnostics when useful. Explain the scope
  and define each measure's computation and interpretation; specify an
  optimization direction only when a higher/lower comparison is meaningful.
- Register the study's own datasets and metrics in protocol.registration within its contract. Cover the comparisons required by that contract; do not automatically
  inherit the main experiment's entire comparison matrix.
- Keep data access, preprocessing, tuning opportunities, and resource budgets
  comparable, except for the factor deliberately varied. Explain unavoidable
  differences and limit conclusions accordingly.
- Choose repetitions and sample sizes according to stochastic variation,
  required precision, and available resources. Preserve per-repetition values
  and account for uncertainty when interpreting effects.
- Define `full` settings for final evidence. Add reproducible `iteration` settings only
  when a cheaper development run is useful; explicitly specify data, execution and
  evaluation differences while retaining this study's dataset/metric coverage.
  Keep comparisons fair within each mode. Otherwise reuse `full` directly.
  Smoke tests remain separate engineering checks. Here `full` covers the complete designated
  evaluation scope of this supporting study; it need not duplicate every main
  experiment dataset. Keep tuning data separate from held-out final tests.

Register and execute one experiment at a time using the shared
[experiment registration guide](experiment-lifecycle-guide.md).
Register selected full results using the
[results registration guide](contract-filling-guide.md).
Use findings to select the next study; retain negative results and unresolved
explanations rather than choosing only evidence favorable to the method.
