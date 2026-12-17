# Contributing to Copanion

Thank you for improving Copanion. This repository contains a long-lived agent
runtime, user-facing surfaces, domain skills, and external integrations. Changes
must preserve behavioral contracts across all of them.

## Before You Change Code

1. Read the [architecture](docs/design/architecture.md) and
   [development conventions](docs/design/conventions.md).
2. Use the [implementation guide](docs/development/implementation-guide.md) to
   locate the owning abstraction.
3. Read the relevant skill's `SKILL.md` and completion criteria when changing a
   skill workflow.
4. Check the worktree before editing. Do not overwrite unrelated local changes.

## Design Boundaries

- Platform surfaces consume `Agent.run_events()` or wrappers over that stream.
- The agent harness owns generic control flow, completion, lifecycle, time/cost
  policy, and workspace primitives.
- Skills own domain-specific workflow, artifact, and validator logic.
- Substrate modules provide model, memory, browser, shell, file, and MCP
  capabilities; they do not own agent-loop policy.
- A terminal event's `success` and `reason` fields are authoritative. Do not
  infer success from `type == "final_result"`.

See [Extending Copanion](docs/development/extending.md) for supported extension
points.

## Development Setup

Use the checked bootstrap script. UV is the default and creates `.venv` from
`pyproject.toml` and `uv.lock`:

```bash
bash scripts/bootstrap_test_env.sh
source .venv/bin/activate
```

To use an isolated Python 3.11 Conda environment instead:

```bash
bash scripts/bootstrap_test_env.sh --manager conda --env-name copanion-tests
conda activate copanion-tests
```

Some suites require optional or system dependencies. See
[Testing](docs/development/testing.md) before interpreting environment-related
failures.

## Test Expectations

Run the narrowest behavior test first, then the broader affected surface:

```bash
python -m pytest tests/test_runtime_seam.py -q
python -m pytest -m "not e2e and not integration" -q
```

Changes to terminal semantics, completion, sessions, prompts, or tools require
focused regression tests. Changes to skill validators require both direct
validator tests and at least one framework integration test.

Before submitting:

```bash
python -m compileall -q src
python -m pytest -m "not e2e and not integration" -q
git diff --check
```

Do not hide skipped environment requirements. Report missing tools or optional
dependencies explicitly.

## Documentation

Update documentation with the code when changing:

- public APIs or CLI flags;
- event types or terminal semantics;
- configuration keys;
- runtime profiles or loop strategies;
- session/workspace layout;
- completion, time, cost, or artifact policies;
- skill workflow contracts.

Use [docs/README.md](docs/README.md) to choose the correct destination.

## Commits and Pull Requests

- Keep changes focused and explain the behavioral problem being fixed.
- Include tests that would fail before the change.
- Call out migration or compatibility effects.
- Do not include generated runtime state, secrets, local `.env` files, model
  caches, or task workspaces.
- Do not commit unrelated formatting or worktree changes.
