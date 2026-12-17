# Baseline assets

| File | Role |
| --- | --- |
| `official-files.json` | Pinned upstream commit, paths, Git blob hashes and byte counts |
| `recipe.json` | Original FLAME hyperparameters |
| `train_bound.py` | Preserved output/evidence adapter around the official trainer |
| `score.py` | Independent scorer for compact predictions and frozen labels |
| `task-contract.json` | Portable task requirements and evaluation boundaries |
| `ml-trainer-light-0.2.4.zip` | Unchanged historical research Skill |

The adapter, scorer and recipe come from the original October 12, 2026 setup.
The helper scripts in `../scripts/` adapt that setup to a new root directory and
explicitly selected GPUs. They do not change the baseline model.

Official FLAME source, datasets and teachers are obtained by `prepare.py` and
verified against `official-files.json`. They are kept in the ignored run
directory, together with the upstream license. The archive is our research
Skill, not a redistribution of FLAME code or training data.

Follow the [reproduction guide](../README.md) for preparation and launch.
