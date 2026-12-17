# Evaluation Setup Completion Criteria

Review the active experiments assigned to this stage. Keep them active until
ACCEPT is approved. Limit the review to the following two checks:

- **Full results:** check whether each contract-listed baseline has submitted
  results from the registered `full` configuration, using the selected results
  and corresponding saved run evidence. Smoke, iteration-only, failed, partial,
  or missing runs do not count as full results.
  Verify that selected full results retain complete inference artifacts and
  trained method parameters (if applicable), with their locations registered
  in the corresponding `evidence`.
- **Sufficient reproduction attempts:** for baselines with missing full results
  or performance below the reproduction target, inspect the recorded paper
  comparison, version history, fixes, configuration trials, and reruns. Check
  whether substantive attempts were made and the remaining gap or blocker is
  explained. When attempts are insufficient, identify the concrete missing work;
  when sufficient, accept the documented remaining gap without requiring exact
  equality with the paper. Missing full results remain explicitly pending.

Assess available results and reproduction attempts, not the execution sequence
or completion of a separate testing procedure. Report findings for these two
checks with supporting evidence. Proposed-method results are outside this
stage's review scope.
