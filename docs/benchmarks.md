# Agent benchmarks

[Back to the project README](../README.md#benchmark-performance)

Copanion is evaluated on general-purpose agent benchmarks covering terminal, coding, and security tasks. The results below compare agents across these benchmarks and examine reasoning effort on SWE-bench Verified.

Each result lists the agent, model, and reasoning effort used. Scores are reported as percentages for each benchmark.

## Performance across agent benchmarks

### TerminalBench 2.1

[Official benchmark](https://www.tbench.ai/news/terminal-bench-2-1) · [Dataset](https://huggingface.co/datasets/harborframework/terminal-bench-2.1)

| Agent | Model | Reasoning effort | Score (%) |
| --- | --- | --- | ---: |
| **Copanion** | GPT-5.4 | xhigh | 79.78 |
| Codex CLI | GPT-5.4 | xhigh | 77.30 |
| Terminus 2 | GPT-5.4 | xhigh | 54.80 |
| Terminus 2 | GPT-5.5 | xhigh | 78.00 |
| Codex | GPT-5.6 Terra | max | 78.40 |
| Claude Code | Opus 4.7 | max | 68.90 |

### JobBench

[Official benchmark](https://job-bench.github.io/) · [Dataset](https://huggingface.co/datasets/JobBench/job-bench)

| Agent | Model | Reasoning effort | Score (%) |
| --- | --- | --- | ---: |
| **Copanion** | GPT-5.4 | xhigh | 33.07 |
| OpenCode | GPT-5.4 | xhigh | 32.20 |

### WorkBuddy Code

[Official benchmark](https://github.com/Tencent/workbuddy-bench#overview) · [Dataset](https://huggingface.co/datasets/tencent/workbuddy-bench)

We evaluate all agents on the full dataset (**80 tasks**).

| Agent | Model | Reasoning effort | Score (%) |
| --- | --- | --- | ---: |
| **Copanion** | GPT-5.5 | xhigh | 78.40 |
| CodeBuddy Code | GPT-5.5 | xhigh | 72.90 |
| Claude Code | GPT-5.5 | xhigh | 76.63 |
| CodeBuddy Code | Claude Opus 4.8 | max | 74.43 |
| CodeBuddy Code | DeepSeek V4 Pro | max | 76.82 |
| Claude Code | DeepSeek V4 Pro | max | 64.59 |

### WorkBuddy Security

[Official benchmark](https://github.com/Tencent/workbuddy-bench#overview) · [Dataset](https://huggingface.co/datasets/tencent/workbuddy-bench)

We evaluate all agents on the full dataset (**60 tasks**).

The aggregate score includes partial and timeout scores according to the benchmark's scoring rules. Evaluation stays within the benchmark's prescribed time limits.

| Agent | Model | Reasoning effort | Score (%) |
| --- | --- | --- | ---: |
| **Copanion** | GPT-5.5 | xhigh | 64.01 |
| CodeBuddy Code | GPT-5.5 | xhigh | 64.39 |
| CodeBuddy Code | DeepSeek V4 Pro | max | 62.61 |
| Claude Code | DeepSeek V4 Pro | max | 58.73 |
| CodeBuddy Code | Gemini 3.5 Flash | high | 59.37 |

## Reasoning effort on SWE-bench Verified

[Official benchmark](https://www.swebench.com/SWE-bench/) · [Dataset](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Verified)

All six agents use **GPT-5.4** (model version **2026-03-05**) on **500 tasks**, evaluated with the **official Docker harness**. Each agent is evaluated with reasoning disabled and with high reasoning effort. Scores measure the percentage of tasks resolved; changes are expressed in percentage points.

| Agent | Reasoning disabled (%) | High reasoning (%) | Change (percentage points) |
| --- | ---: | ---: | ---: |
| Hermes | 48.2 | 79.6 | +31.4 |
| OpenClaw | 58.4 | 79.2 | +20.8 |
| Copilot | 58.8 | 77.2 | +18.4 |
| **Copanion** | 61.8 | 76.8 | +15.0 |
| Codex | 58.0 | 76.6 | +18.6 |
| DeerFlow | 51.6 | 73.6 | +22.0 |
