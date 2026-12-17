# CLI Agent Simulation Runbook

This directory is the **command-line counterpart** of `tests/agent_simulations`
(which drives the WebUI). It contains realistic Copanion **interactive CLI chat**
simulations that should be launched manually when a user asks for human-like
end-to-end validation of the terminal experience.

Where the WebUI runbook drives a browser + WebSocket, this runbook drives the
real `copanion chat` REPL inside a **pseudo-terminal (PTY)** and "types" prompts
at it exactly like a human would — then captures the terminal transcript and any
generated files and scores each case.

If a user says `please run tests/agent_simulations_cli/README.md` and does not
name a case or suite, run the default suite from `cases.json`, currently
`default_smoke`. Do not silently reduce the run to a single case.

## Pasteable Requests

```text
Please run tests/agent_simulations_cli/README.md and diagnose the result.
```

```text
Please run tests/agent_simulations_cli/README.md with suite=interactive_smoke and diagnose the result.
```

```text
Please run tests/agent_simulations_cli/README.md with suite=browser_smoke and diagnose the result.
```

```text
Please run tests/agent_simulations_cli/README.md with all_cases=true and diagnose the result.
```

```text
Please run tests/agent_simulations_cli/README.md with case_id=memory_followup_multiturn and diagnose the result.
```

## Agent Contract

When a coding agent runs this runbook, it should:

1. Read this README and `cases.json`.
2. If the user named `case_id`, run exactly that one case.
3. If the user named `suite`, run every case in that suite.
4. If the user asked for all cases, run every case listed in `cases.json`,
   including slow/costly cases.
5. If neither was named, run the default suite from `cases.json`.
6. Launch the Copanion interactive CLI through `run_cli_simulation.py` (it spawns
   `copanion chat --plain` in a PTY).
7. Inspect each generated case report and the suite report.
8. For cases with candidate artifacts (screenshots / generated images / PDFs),
   open the artifact and verify its content matches the request.
9. Produce a final bug diagnosis for the user.

Do not modify Copanion source code during an observe-only run unless the user
explicitly asks for a fix. Do not commit changes from this folder unless the
user explicitly asks.

## Files

- `cases.json`: realistic user prompts (single-turn) and multi-turn `turns`
  conversations, suite definitions, and per-case review checks.
- `run_cli_simulation.py`: spawns `copanion chat` in a PTY, drives each case,
  captures transcript/answers/artifacts, scores them, and writes reports.

## How It Works (and the two case shapes)

The interactive REPL uses `prompt_toolkit`, which requires a terminal, so the
runner uses **`pexpect`** to allocate a PTY. The `--plain` renderer emits stable,
parseable line markers:

```text
[copanion] <model>, <N> tools, memory <on/off>      # banner — CLI is READY
[tool] <name> -> <status> (<dur>s)                  # a tool call
[assistant] <final answer text>                     # the turn's final answer
[stats] <S> steps, <T> tools, <X>s, <in>/<out> ...  # turn COMPLETE
[exit] <turns> turns, <tools> tool calls.           # goodbye
```

Two case shapes in `cases.json`:

- **Single-turn** (`"prompt": "..."`): launched with `copanion chat --plain
  --exit-after "<prompt>"`. The CLI runs one turn and exits. Simple and robust.
- **Multi-turn** (`"turns": ["...", "..."]`): a *live* REPL conversation. The
  runner waits for the banner, sends each turn, waits for that turn's `[stats]`
  line, then sends `/exit`. This is the part that proves the agent carries
  conversational context across turns, just like a real human session.

Scheduler/post-wait prompt cases are the exception to normal single-turn
execution: even if they use `"prompt"`, the runner drives them through the live
REPL and keeps the process open for `post_final_wait_sec`, so delayed scheduled
delivery can be observed in the transcript.

> **Implementation note (important if you extend the runner):** the REPL's
> `prompt_toolkit` key bindings map **Ctrl-J (`\n`)** to *insert a newline* and
> only **Ctrl-M (`\r`, the Enter key)** to *submit*. `pexpect.sendline()` sends
> `\n`, which does **not** submit — so the runner submits with `child.send(text
> + "\r")`. Do not switch it back to `sendline`.

## Prerequisites

Run from the repository root. If you are elsewhere, first locate the repo and
`cd` into it:

```bash
cd "$(git rev-parse --show-toplevel)"
```

The project should have model/API credentials available through `.env` or the
shell. The runner sets these defaults for disposable CLI runs:

```bash
BYPASS_APPROVALS=true
WRITE_PERMISSION_LEVEL=full
FILE_BASE_PATH=/tmp/copanion-cli-sim-...
TERM=xterm-256color
```

`pexpect` is required:

```bash
pip install pexpect
```

The runner launches the `copanion` console script (installed by
`pip install -e .`). Note: `python -m copanion.cli.entry` does **not** work
(no `__main__` guard) — always use the `copanion` console script, which the
runner locates automatically next to the active interpreter.

## Step 1: List Cases And Suites

```bash
python tests/agent_simulations_cli/run_cli_simulation.py --list-cases
python tests/agent_simulations_cli/run_cli_simulation.py --list-suites
```

Representative suites:

```text
default_smoke      basic QA + merged weather table + a browser primitive  (default)
fast_smoke         shortest, lowest-cost smoke run
interactive_smoke  the multi-turn conversations (memory follow-up, refine, slash commands)
interactive_tools_smoke multi-turn conversations that must invoke multiple tools
browser_smoke      browser-heavy cases
screenshot_smoke   screenshot artifact + visual-inspection cases
loop_strategy_smoke profile/loop-selection cases
long_horizon_smoke slow deep-research case
all_cases          virtual suite containing every case from cases.json
```

Slow or costly cases require explicit user intent (they live in `all_cases`):

```text
deep_research_ai_scientist
auto_research_medical_review
image_generation_collage
```

## Step 2: Run The Default Suite

This is the command to use when the user says only "run this README":

```bash
python tests/agent_simulations_cli/run_cli_simulation.py \
  --output-dir /tmp/copanion-cli-agent-sim-runs
```

## Step 3: Run A Specific Suite Or Case

Run the multi-turn interactive suite:

```bash
python tests/agent_simulations_cli/run_cli_simulation.py \
  --suite interactive_smoke \
  --output-dir /tmp/copanion-cli-agent-sim-runs
```

Run every case (including slow/costly):

```bash
python tests/agent_simulations_cli/run_cli_simulation.py \
  --all-cases \
  --output-dir /tmp/copanion-cli-agent-sim-runs
```

Run a single case:

```bash
python tests/agent_simulations_cli/run_cli_simulation.py \
  --case-id memory_followup_multiturn \
  --output-dir /tmp/copanion-cli-agent-sim-runs
```

Useful flags:

```text
--no-browser   launch chat with --no-browser for non-web cases (faster)
--keep-mcp     do NOT pass --no-mcp (MCP is skipped by default for speed)
--model NAME   override the LLM model
```

The runner prints report paths, for example:

```text
PASS: capital_countries
Report: /tmp/copanion-cli-agent-sim-runs/20260614T180000Z_cli_default_smoke/capital_countries/report.md
Suite report: /tmp/copanion-cli-agent-sim-runs/20260614T180000Z_cli_default_smoke/suite_report.md
```

The printed `FILE_BASE_PATH` is a suite root. Each case gets its own
numbered child directory, and artifact checks only scan that case directory.

## Step 4: Inspect Evidence

For a suite, always inspect:

- `suite_report.md`
- every linked case `report.md`
- every linked `transcript.txt` (the full captured terminal session)
- every linked `final_answer.txt`
- every linked `report.json`

For screenshot/image cases, also open the files under `Candidate Artifacts`
in `report.md` (they live under the run's disposable `FILE_BASE_PATH`, printed
at the end of the run) and verify the visible content matches the request. Do
not treat the word "screenshot" in the final text as sufficient.

## Step 5: Final Diagnosis

After inspecting the artifacts, respond to the user with this shape:

```markdown
**Result:** PASS | FAIL | NEEDS_REVIEW

**Suite Or Case:** `<suite_name or case_id>`

**What I Ran:**
`<exact command>`

**Evidence:**
- Suite report, if any: `<path>`
- Case reports: `<paths>`
- Transcripts / final answers: `<paths>`
- Candidate artifacts inspected, if any: `<paths>`

**Diagnosis:**
- Say whether the CLI launched, reached its ready banner, accepted each typed
  turn, showed tool/step activity, and produced final answers.
- For multi-turn cases, say whether the agent correctly used context from
  earlier turns.
- Summarize pass/fail/needs-review per case.
- For screenshot/image cases, say what was visible in the inspected file.
- If something failed, identify the likely area: CLI launch/bootstrap, PTY input
  submission, turn execution / streaming, backend agent execution, tool/browser
  behavior, final rendering, or artifact persistence.

**Follow-up:**
- Mention the smallest useful next step (rerun a single case, inspect a
  transcript, or fix a specific code path).
```

Keep the final diagnosis concise but evidence-backed.

## Result Semantics

`PASS` means the CLI completed and the configured checks passed.

`FAIL` means the CLI failed to launch, errored, timed out before any answer, or
violated a case-specific check.

`NEEDS_REVIEW` means a final answer was captured but the automated heuristic
cannot confidently decide (e.g. no checks defined, or a turn timed out yet a
partial answer still satisfied the checks). The coding agent should use the
saved transcript and any artifacts to make the final call.

Image/screenshot checks combine automation and judgment:
`requires_image_artifact: true` only confirms that an image file (≥5 KB) exists
under the current case's isolated `FILE_BASE_PATH`; the coding agent still
needs to open and inspect it.

## Optional Preflight

These checks are useful after editing this folder:

```bash
python -m json.tool tests/agent_simulations_cli/cases.json >/dev/null
python -m py_compile tests/agent_simulations_cli/run_cli_simulation.py
python -m pytest tests/test_cli_simulation_runner.py
```

This directory is for coding-agent simulations, not CI pytest.
