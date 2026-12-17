<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-header-dark.svg">
    <img src="docs/assets/readme-header-light.svg" alt="Copanion — A generalist AI agent for trustworthy auto research." width="100%">
  </picture>
</h1>

<p align="center">
  <a href="https://arxiv.org/abs/2612.04936"><strong>Paper</strong></a> &nbsp; | &nbsp;
  <a href="#auto-research">Auto Research</a> &nbsp; | &nbsp;
  <a href="#getting-started">Quick Start</a> &nbsp; | &nbsp;
  <a href="docs/README.md">Documentation</a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-15803d?style=flat-square" alt="License: MIT"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&amp;logo=python&amp;logoColor=white" alt="Python 3.10 or newer"></a>
  <a href="docs/usage/running-copanion.md"><img src="https://img.shields.io/badge/interfaces-CLI%20%7C%20WebUI%20%7C%20API-0d9488?style=flat-square" alt="Interfaces: CLI, WebUI, API"></a>
</p>

**Copanion** (**Co**operative AI Com**panion**) is a generalist AI agent that works
alongside researchers. It can review the literature, write and run code, and
draft a paper from the results. You can inspect the evidence behind a finding
and redirect the study while it runs.

## Auto Research

Start with a research question or an existing project. Give Copanion the code
and data you have, the baseline and metrics you care about, and any compute or
time limits. It uses results from earlier experiments to choose what to try next.
You can ask for a literature review, tested code for a new method, or a full study
with a paper and its LaTeX source. [Auto Research guide](docs/usage/auto-research.md)

After launching Copanion, write a prompt describing your research goals and
what you would like it to deliver. For example:

> Use Auto Research to investigate better ways to train vector-quantized
> autoencoders, focusing on gradient propagation through the quantization step.
> Review related work, develop and test a promising method, and write a research
> paper presenting the approach and experimental findings.

Example output: [a Copanion-generated research paper →](examples/auto-research/rotation-vq/README.md)

## Research in action

### Building a recommender system with AI

In this “AI builds AI” study, Copanion designed, trained, and evaluated variants
of FLAME, a sequential recommender that predicts a user’s next item from their
interaction history. Across six datasets, the mean validation score rose from
**0.1235** for the starting model to **0.1328** for the best variant.
[Evaluation protocol](examples/recommendation/README.md#2-fixed-evaluation-protocol)

When averaging two checkpoints lowered the validation score, Copanion borrowed
an idea from another branch of the search. It updated only the embeddings that
encode each item’s position in the sequence. That variant outscored its parent
on the same validation split. [Experiment history](https://arxiv.org/html/2612.04936#A3.SS3)

<img src="examples/recommendation/artifacts/replay/gifs/rec-copanion.gif" alt="Replay of the FLAME study. The tree shows how candidate methods are related. The curve rises when a completed experiment sets a new best validation score." width="100%">

[Explore the saved experiments](examples/recommendation/artifacts/replay/README.md#open-the-replay) · [Run the FLAME example](examples/recommendation/README.md)

### LLM post-training

Copanion tested training data and fine-tuning recipes for Qwen3-4B-Base. On the
first 50 questions of the GPQA Main development set, the base model answered
**9** correctly and the best post-trained checkpoint answered **25**.

<img src="examples/recommendation/artifacts/replay/gifs/ptb-copanion.gif" alt="Copanion’s Qwen3-4B-Base post-training run. The tree tracks model variants and the curve shows the best score reached on 50 GPQA Main development questions." width="100%">

<a name="benchmark-performance"></a>

## General benchmark performance

Copanion also runs terminal, coding, and security tasks. The chart shows its
scores on TerminalBench 2.1, JobBench, WorkBuddy Code, and WorkBuddy Security,
along with the model and reasoning setting for each run.

<picture>
  <source media="(prefers-color-scheme: dark) and (max-width: 640px)" srcset="docs/assets/benchmarks/agent-benchmarks-dark-mobile.svg">
  <source media="(max-width: 640px)" srcset="docs/assets/benchmarks/agent-benchmarks-light-mobile.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmarks/agent-benchmarks-dark.svg">
  <img src="docs/assets/benchmarks/agent-benchmarks-light.svg" alt="Copanion scores 79.78% on TerminalBench 2.1, 33.07% on JobBench, 78.40% on WorkBuddy Code, and 64.01% on WorkBuddy Security. The chart lists the model and reasoning effort for each result." width="100%">
</picture>

On **SWE-bench Verified**, Copanion resolved **76.8% of 500 tasks** with GPT-5.4
at high reasoning effort, up from **61.8%** with reasoning disabled. Both runs
used the official Docker harness.

<picture>
  <source media="(prefers-color-scheme: dark) and (max-width: 640px)" srcset="docs/assets/benchmarks/reasoning-effort-dark-mobile.svg">
  <source media="(max-width: 640px)" srcset="docs/assets/benchmarks/reasoning-effort-light-mobile.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmarks/reasoning-effort-dark.svg">
  <img src="docs/assets/benchmarks/reasoning-effort-light.svg" alt="SWE-bench Verified resolve rates with reasoning disabled and high reasoning effort, using GPT-5.4 on 500 tasks. Copanion improves from 61.8% to 76.8%." width="100%">
</picture>

[Evaluation settings and full benchmark results](docs/benchmarks.md)

## Getting started

You need Git, **Python 3.10+** (3.11 recommended), and a model endpoint that
supports tool calling and streaming.

### 1. Install Copanion

On macOS or Linux, clone the repository and install Copanion in a virtual environment.

```bash
git clone https://github.com/research-release/copanion.git
cd copanion
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m playwright install chromium
cp .env.example .env
```

<details>
<summary>Windows PowerShell</summary>

```powershell
git clone https://github.com/research-release/copanion.git
cd copanion
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
python -m playwright install chromium
Copy-Item .env.example .env
```

</details>

[Installation and troubleshooting](QUICKSTART.md) · [Docker setup](DOCKER_README.md)

### 2. Connect a model

Open `.env` and set your provider’s API base URL, key, and model ID. For an
OpenAI-compatible Chat Completions endpoint, use these settings.

```dotenv
LLM_PROTOCOL=openai
API_TYPE=APIKey
OPENAI_BASE_URL=https://your-provider.example/v1
OPENAI_API_KEY=your-api-key
OPENAI_MODEL=your-model-id
OPENAI_USE_RESPONSES_API=false
```

If your endpoint serves chat models only, set `MEMORY_ENABLED=false` for the
first run or configure a separate embedding endpoint. [Model providers and embeddings](docs/usage/model-connections.md)

### 3. Start your first study

To see interactive research reports, launch the WebUI from the repository root.

```bash
copanion serve --host 127.0.0.1 --port 8000
```

Open [the local chat](http://127.0.0.1:8000/chat) and start a conversation.
For a terminal session, run:

```bash
copanion chat --new-session
```

Paste the [Auto Research prompt above](#auto-research), or describe your own
research question and desired deliverables. Include your available compute,
any resource limits, and the location of existing code or data. Copanion can
carry the study through literature review, experiments, analysis, and paper
writing in the same conversation.

See the [Rotation-VQ case study](examples/auto-research/rotation-vq/README.md)
for a generated paper and experimental results. For the six-dataset recommendation
study, see the [FLAME preparation and baseline instructions](examples/recommendation/README.md#3-prepare-the-environment-and-original-baseline).

### Follow a study and pick it up later

During a supported experiment, open **Research progress** to see how candidate
methods are related and when a run improved the score. In a WebUI report you
can inspect the supporting files, ask why a variant failed, or give Copanion
a new direction. From the terminal, `copanion resume --last` reopens your latest
conversation and waits for your next instruction. [Live viewer](docs/usage/live-research-viewer.md) · [Saved sessions](docs/usage/context-resume.md)

## Documentation

| Guide | What you will find |
| --- | --- |
| [Auto Research](docs/usage/auto-research.md) · [Live viewer](docs/usage/live-research-viewer.md) | Study setup, exploration, evidence, reports, and deliverables. |
| [Research-to-paper example](examples/auto-research/rotation-vq/README.md) | A complete generated manuscript, method summary, and experimental results. |
| [Recommendation reproduction](examples/recommendation/README.md) | Pinned code and data, baseline checks, task prompt, and replays. |
| [Model connections](docs/usage/model-connections.md) · [Configuration](docs/configuration.md) | Providers, local servers, embeddings, and storage. |
| [Running Copanion](docs/usage/running-copanion.md) · [Session resume](docs/usage/context-resume.md) | CLI, WebUI, API, and saved conversations. |
| [Files](docs/usage/files.md) · [Memory](docs/usage/memory-and-experience.md) · [Scheduling](docs/usage/scheduling.md) | Documents, retained knowledge, reusable lessons, and recurring tasks. |
| [Integrations and extensions](docs/README.md#workflows-and-integrations) | Setup guides for connecting services and adding capabilities. |
| [Architecture](docs/design/architecture.md) · [Development](docs/development/implementation-guide.md) · [Extensions](docs/development/extending.md) | Runtime design and implementation guides. |

[Browse all documentation →](docs/README.md)

## License

Copanion is licensed under the [MIT License](LICENSE).
