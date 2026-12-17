# Reproducing the recommendation study

Start from the original **FLAME** implementation and its six published datasets,
reproduce the reference results, then let Copanion improve the model through
iterative research. The included replay preserves the historical method trees,
performance curves, hypotheses and parent evidence.

- [Open the saved exploration replay](artifacts/replay/README.md)
- [Inspect the starting task prompt](prompts/start-research.txt)
- [Inspect the pinned official files](baseline/official-files.json)

## 1. Reference implementation and data

The baseline is [woo-joo/FLAME_SIGIR26](https://github.com/woo-joo/FLAME_SIGIR26),
pinned to commit [`9e874bb0f7f462251755a57cc34596db2cadcd05`](https://github.com/woo-joo/FLAME_SIGIR26/tree/9e874bb0f7f462251755a57cc34596db2cadcd05).
The paper is [FLAME: Condensing Ensemble Diversity into a Single Sequential
Recommender](https://arxiv.org/abs/2604.04038).

| Dataset | Official file | Users | Catalog items | Interactions |
| --- | --- | ---: | ---: | ---: |
| Beauty | `amazon-beauty.txt` | 22,363 | 12,101 | 198,502 |
| Sports | `amazon-sports.txt` | 35,598 | 18,357 | 296,337 |
| Toys | `amazon-toys.txt` | 19,412 | 11,924 | 167,597 |
| Video Games | `amazon-games.txt` | 24,303 | 10,672 | 231,780 |
| Yelp | `yelp.txt` | 29,915 | 21,572 | 345,186 |
| MovieLens-1M | `ml-1m.txt` | 6,040 | 3,416 | 999,611 |

The preparation script downloads **22 original files, about 34 MB**: source,
license and environment specification, all six dataset files, and all six
author-provided frozen SASRec checkpoints. Each file must match the recorded
Git blob and byte count; a SHA-256 receipt is also written. Downloads stay in the
local run directory so the repository does not duplicate datasets and weights.

FLAME's source is distributed under its upstream **GPL-3.0 license**. The
download retains that license; Copanion's MIT license does not replace upstream
terms. Refer to the dataset providers' terms for data use. The teachers are the
authors' supplied checkpoints; their training history was not independently
audited.

## 2. Fixed evaluation protocol

| Component | Setting |
| --- | --- |
| Task | Next-item sequential retrieval over the full item catalog |
| Users | All users in each official file; no sampled user cohort |
| Sequence handling | Official `max_len=50`; retain the final 53 interactions |
| Training | `items[:-2]` of the retained sequence |
| Search validation | Penultimate interaction |
| Reserved test | Last interaction; never used for Search or model selection |
| Checkpoint selection | Validation NDCG@20 |
| Scoring | Official seen-history score zeroing and `argsort` semantics |
| Seed | 42 |
| Training recipe | Original defaults, up to 200 epochs, patience 30 |
| Recorded metrics | NDCG@10, HR@10, NDCG@20, HR@20, on a 0–1 scale |

The historical study's Pareto objectives are **NDCG@10 and HR@10 across all six
datasets**. The displayed **Mean24** averages the four metrics above across the
six datasets with equal weights. It summarizes one complete method's results;
it does not combine each dataset's best score from different methods.

The official mask zeros scores for the truncated seen history. It does not
filter every item in the full untruncated history or replace those scores with
negative infinity. Keep these details fixed for comparisons. The portable task
prompt also carries forward the user's later clarification to preserve
retrieval and exclude a second-stage Top-K reranker.

## 3. Prepare the environment and original baseline

Use Linux with an existing CUDA-enabled PyTorch environment and Git. The original
study used Python 3.10, PyTorch with CUDA 12.8 and up to four RTX PRO 4500 GPUs.
Inspect the downloaded `official/env.yml` for upstream dependencies. The
baseline adapter imports upstream `train.py` with one quote-only f-string
substitution for Python 3.10 compatibility; model, loss and training logic are
unchanged. [train_bound.py](baseline/train_bound.py),
[score.py](baseline/score.py) and [recipe.json](baseline/recipe.json) are the
preserved baseline adapter, independent scorer and recipe from the original run.

Install Copanion using the [project instructions](../../README.md#getting-started).
The training Python needs `torch`, `numpy` and `scipy`. Reuse an existing working
environment when possible. Run the following from the repository root:

```bash
python examples/recommendation/scripts/prepare.py
```

The default destination is `examples/recommendation/run/` (ignored by Git).
Use `--root /absolute/path/to/new-study` for a different location, and pass the
same `--root` to subsequent scripts. Existing initialized studies are rejected.
`--fetch-only` downloads and verifies inputs and prepares labels without
creating candidates, running training or calling a model API.

Preparation creates this layout:

```text
run/
  agent-data/skills/ml-trainer-light/   # Exact historical 0.2.4 Skill
  workspace/
    methods/flame-original/           # Official source + adapter, in a Git repo
    study/
      data/datasets/                  # Six original sequence files
      data/frozen_weights/            # Six original SASRec teachers
      data/*-search.json              # Validation labels and file identity
      data/*-full.json                # Reserved test labels; not scored
      eval/score.py                   # Frozen independent scorer
      study.json                     # Protocol and bound reference candidate
  ops/                               # Hash receipts, baseline plans, prompt
```

The pinned [Skill archive](baseline/ml-trainer-light-0.2.4.zip) has SHA-256
`5e121369e6827b7997215662cd76649b5244b9eb495caa7f45134c7be5d5d3f6`.
It is included for this historical reproduction, independent of the current
research skills elsewhere in the repository.

## 4. Run and verify the baseline before research

Check which GPUs are available and explicitly allocate them. For one GPU:

```bash
nvidia-smi
python examples/recommendation/scripts/run_baselines.py --gpus 0
```

With four available GPUs, use `--gpus 0,1,2,3`. Up to four training lanes are
supported, each running its datasets sequentially. Use the same training Python
as in preparation; the frozen Skill binds that interpreter to the runs.

This step trains all six original baselines, saves one best checkpoint per run,
writes compact top-20 predictions and logs, and checks the independent scorer
against the official metric functions. It marks `ops/prepared.json` as ready
only after every baseline succeeds and the metric parity checks pass. No LLM
research is started by this command.

If interrupted, inspect the existing run evidence and running processes before
recovery. The batch receipt deliberately prevents blind redispatch of a
partially completed batch. Do not delete it while a trainer is still active.

Historical reference results are preserved in
[original-baseline-results.json](artifacts/original-baseline-results.json):

| Dataset | Val NDCG@10 | Val HR@10 | Val NDCG@20 | Selected epoch |
| --- | ---: | ---: | ---: | ---: |
| Beauty | 0.068450 | 0.115861 | 0.078666 | 73 |
| Sports | 0.040006 | 0.068234 | 0.046939 | 16 |
| Toys | 0.075992 | 0.124150 | 0.085504 | 30 |
| Games | 0.089524 | 0.162120 | 0.107848 | 34 |
| Yelp | 0.038245 | 0.072372 | 0.048168 | 15 |
| ML-1M | 0.145984 | 0.271854 | 0.175157 | 165 |

These are measured Search validation results, not the paper's test scores.
Hardware and library versions can change numerical results. A fresh run must
retain its own measured baseline rather than substituting these archived values.

## 5. Start Copanion and submit the task

Configure a local `.env` using the [generic API guide](../../docs/usage/model-connections.md).
The historical research model was `gpt-5.6-sol`; use that exact model if your
provider exposes it. Record the model, provider, Copanion Git revision and
environment versions for any new run. A changed runtime or model is a new
replication, not a deterministic replay of the archived trajectory.

The starter checks baseline readiness and launches the native API in the
foreground with a dedicated data directory and the frozen Skill:

```bash
python examples/recommendation/scripts/start_copanion.py --env-file .env
```

Open **http://127.0.0.1:18526/** and paste the generated
`run/ops/research-prompt.txt`. It adds your absolute workspace and training
interpreter paths to [this prompt template](prompts/start-research.txt).
Before submitting, append your
allocated GPU IDs and any desired budget to the prompt. The original task did
not prescribe a gain threshold or time budget. The native interface allows
follow-up instructions during research; the startup helper does not dispatch
or restart research automatically.

For a remote host, keep the API bound to loopback and use SSH forwarding:

```bash
ssh -L 18526:127.0.0.1:18526 your-host
```

The starting prompt describes a new experiment: the six-dataset objective,
the `ml-trainer-light` skill, the official baseline repository and revision,
local input paths, and the evaluation setting. Research workflow and stopping
decisions follow the skill and any additional requirements you supply.
Baseline preparation above provides the inputs for this new experiment;
the prompt does not resume an earlier exploration trajectory.

[original-start-prompt.txt](prompts/original-start-prompt.txt) preserves the
October 12 launch wording with machine paths and the relay address replaced by
placeholders. It is a historical record, not the prompt submitted by this
example. The current prompt is a concise task description for a new experiment.
The historical run also received live steering and operational repairs; a new
run is not expected to reproduce the exact subsequent sequence of methods.

## 6. Inspect the preserved results

The [replay directory](artifacts/replay/README.md) includes the HTML viewer,
four GIFs and normalized evidence. Open `artifacts/replay/index.html` after
downloading the repository. To rebuild it from the included templates:

```bash
python scripts/demo/build_site.py
```

| Historical recommendation view | Baseline Mean24 | Best observed Mean24 |
| --- | ---: | ---: |
| Copanion | 0.1234904210 | 0.1327635367 |
| Codex | 0.1234904210 | 0.1316689766 |

These are the preserved October 23, 2026 validation trajectories. The viewer
includes incomplete and excluded nodes for context, but only comparable
complete results advance the curve. New runs do not automatically overwrite
this historical replay. See the [scope and evidence notes](artifacts/replay/README.md#study-scope)
for the GPQA views, record definitions and comparison limitations.
