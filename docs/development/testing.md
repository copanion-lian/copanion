# Testing Copanion

Copanion has unit tests, deterministic integration tests, and external end-to-end
tests. Use the lightest environment that can prove the behavior under change.

## Environment

Create and verify the project, development dependencies, and Playwright browser
in one environment. UV is the default:

```bash
bash scripts/bootstrap_test_env.sh
source .venv/bin/activate
```

An isolated Python 3.11 Conda environment is also supported:

```bash
bash scripts/bootstrap_test_env.sh --manager conda --env-name copanion-tests
conda activate copanion-tests
```

Additional suites may require:

| Surface | Requirement |
|---|---|
| ACP/SSE | Included in the project runtime dependencies |
| MCP | Included in the project runtime dependencies |
| Browser | Installed and launch-checked by `bootstrap_test_env.sh` |
| PDF presentation review | Required PyMuPDF package |
| LaTeX export | Tectonic or XeLaTeX, depending on the path tested |
| GPU research skills | CUDA PyTorch and domain packages declared by the skill |

A missing optional/system dependency is not a passing test. Report it separately
and run the affected suite in the environment that provides it.

## Test Layers

### Focused behavior

Run the test that directly exercises the changed branch first:

```bash
python -m pytest tests/test_runtime_seam.py::test_name -q
```

### Deterministic repository suite

```bash
python -m pytest -m "not e2e and not integration" -q
```

The repository config permits reruns for stochastic provider tests. A deterministic
test should not depend on reruns to pass.

### External tests

Tests marked `e2e` or `integration` may use live LLM endpoints, network services,
GPU resources, browser processes, or paid APIs:

```bash
python -m pytest -m "e2e or integration" -q
```

Run these intentionally and record provider/environment details.

## High-Risk Surfaces

Use these suites when changing the corresponding contracts:

| Change | Tests |
|---|---|
| Loop/runtime/lifecycle | `test_runtime_seam.py`, `test_loop_strategies.py` |
| Completion and reflection | `test_completion_controller.py`, `test_review_revise_robustness.py` |
| Time awareness | `test_time_awareness.py`, relevant LSM tests |
| Sessions/workspaces | `test_session_runtime.py`, `test_session_workspace_scenarios.py` |
| CLI terminal outcomes | `test_cli_subagent_flags.py`, `test_cli.py` |
| ACP terminal outcomes | `test_acp.py` |
| Shell execution/receipts | `test_execute_command_failure.py` |
| Auto-research gates | `test_lsm_*`, `test_auto_research_validator_paths.py` |
| Markdown/LaTeX export | `test_md_to_latex.py`, completion validation tests |

## Static Validation

```bash
python -m compileall -q src
git diff --check
git diff --cached --check
```

Use editor diagnostics for changed files, but validate imports with the selected
project interpreter; editor and terminal environments can differ.

## Writing Tests

- Reproduce the failure before changing implementation when practical.
- Assert behavior, not private implementation shape.
- For terminal events, assert `type`, `success`, and `reason` independently.
- For time, inject a controlled clock or anchor rather than sleeping.
- For filesystem state, distinguish absent, corrupt, stale, and valid state.
- Keep network and real-LLM calls behind `e2e`/`integration` markers.
- Do not silently skip a hard requirement; include a clear skip reason.

## Long-Running Evaluation

For autonomous evaluations, use a fresh `FILE_BASE_PATH`, capture JSON events,
stderr logs, a canonical output JSON, code revision/diff fingerprints, and
resource telemetry. Do not modify code or steer the run while evaluating it.
