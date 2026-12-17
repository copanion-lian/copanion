# Pre-PR Minimal Dev Alignment Plan

Date: 2026-08-24
Status: implemented and validated

## Goal

Minimize the eventual PR relative to `origin/dev` while retaining the complete asynchronous research progress-card path. Remove branch-only smoke fixtures, the retry/fallback provider commit, and the separate five-minute research-card cadence.

## Protected Progress-Card Surface

Retain:

- `src/copanion/tools/progress/`.
- Progress publication/action/persistence/replay code in `src/copanion/core/progress_report.py` and `src/copanion/api/server.py`.
- Progress rendering/action relay in `frontend/app.js` and progress CSS.
- `skills/auto-research/progress_contract.md`.
- The progress Core/L1/L2/L3 skills and progress-only registries.
- Each research stage's `## Progress Contract` block.
- User-owned `skills/iai-l0-core-protocol/SKILL.md` without further edits.
- Shared IAI, L1, and L2 authoring contracts.

## Phase 1: Remove Smoke Fixtures and Align Auto-Research

### Delete the 19 files added by `56db52b`

- `skills/auto-research/fixtures/recursive-formal-verification-v1.json`
- Entire `skills/auto-research/fixtures/recursive-formal-verification-v1/`
- `skills/auto-research/scripts/materialize_smoke_experiment.py`
- `skills/auto-research/scripts/materialize_smoke_literature.py`
- `tests/test_smoke_literature_fixture.py`

Do not remove generic smoke tests that already exist on `origin/dev`.

### Restore the master skill

Restore `skills/auto-research/SKILL.md` exactly from `origin/dev`. Dev already contains ordinary `report_progress` guidance, so no progress-specific transplant is needed in the master skill.

### Restore stage skills and transplant progress ownership

For all 13 research stage skills:

1. Save the current `## Progress Contract` block.
2. Restore the complete file from `origin/dev`.
3. Insert only the saved progress block immediately before `## When Done`.

Stages:

- `research-topic-init`
- `research-problem-decompose`
- `research-literature-search`
- `research-literature-screen`
- `research-novelty-check`
- `research-method-design`
- `research-experiment-design`
- `research-code-generation`
- `research-experiment-run`
- `research-result-analysis`
- `research-paper-draft`
- `research-review-verification`
- `research-latex-export`

This removes fixture fast paths and unrelated imported skill drift while retaining durable `LSM/progress/current.json` ownership.

## Phase 2: Remove Retry/Fallback Commit

Reverse commit `91cac87` as one unit because no later commit changed its seven files:

- `.env.example`
- `.env.linux.example`
- `.env.windows.example`
- `docs/configuration.md`
- `src/copanion/llm/openai_client.py`
- `src/copanion/utils/config.py`
- Delete `tests/test_llm_fallback.py`

Use the exact inverse of `91cac87`, not a hand-authored partial rewrite. This removes both the secondary OpenAI-compatible provider and the retry hardening bundled into that commit, restoring the pre-commit primary retry behavior.

The ignored local `.env` currently contains `LLM_FALLBACK_*` values. Remove those locally after the code rollback and before restarting; do not commit `.env`.

## Phase 3: Restore Original Shared Progress Cadence

In `src/copanion/core/progress_report.py`, restore the `origin/dev` cadence behavior:

- Remove `_effective_interval()`.
- Use `_min_interval()` for cooldown and duplicate suppression.
- Remove the research-specific five-minute first-report floor.
- Use `_min_task_seconds()` unchanged for all tasks.

Remove `research_progress_card_interval_seconds` from `src/copanion/utils/config.py`.

Update `docs/design/iai-progress-core-modifications.md` to state that generated research cards use the ordinary progress-report cadence.

Expected original defaults:

- First report floor: 7,200 seconds.
- Shared cooldown: 3,600 seconds.

Progress cards continue to work; only their scheduling returns to the original policy.

## Validation Gates

After smoke cleanup:

```bash
pytest -o addopts='' tests/test_auto_research_skills.py -q
pytest -o addopts='' tests/test_research_progress_layers.py tests/test_iai_progress_sidecar.py tests/test_progress_transport.py -q
```

After fallback rollback:

```bash
pytest -o addopts='' tests/test_hosted_web_search.py tests/test_openai_responses_tools.py -q
```

After cadence rollback:

```bash
pytest -o addopts='' tests/test_progress_report_enhancements.py tests/test_relationship_rituals.py -q
```

Final progress validation:

```bash
pytest -o addopts='' tests/test_api_task_session.py tests/test_progress_card_frontend.py -q
```

Final repository assertions:

- No `recursive-formal-verification-v1` or `pipeline_test_profile` references.
- No tracked `LLM_FALLBACK_*` references.
- No `research_progress_card_interval_seconds` references.
- All 13 research stage skills still reference `progress_contract.md` and `LSM/progress/current.json`.
- A live Core -> L1 -> L2 -> L3 progress sidecar still publishes and replays one card successfully.

## Risks

- Deleting materializers before restoring stage skills leaves broken fixture commands.
- Restoring stage files wholesale without transplanting progress blocks breaks stage-owned progress records.
- Reverting `src/copanion/api/server.py`, `frontend/app.js`, or the progress package broadly can remove progress replay/actions and is out of scope.
- Removing the separate cadence means live cards appear on the original slower schedule; manual/focused tests should trigger publication directly rather than waiting two hours.

## Implementation Result

- Removed the branch-only recursive-formal-verification fixture, materializers,
	and fixture test.
- Restored `auto-research` from `origin/dev`; each of the 13 stage skills now
	equals `origin/dev` plus its single existing `## Progress Contract` section.
- Reversed `91cac87` as a unit and removed local `LLM_FALLBACK_*` settings.
- Restored the shared 7,200-second first-report floor and 3,600-second cooldown;
	removed the research-specific interval.
- Passed all validation commands listed above: 202 auto-research tests, 25
	progress-layer tests, 17 provider tests, 35 cadence/relationship tests, and
	30 session/frontend tests.
- Verified generated detail-card replay on the cleaned server and exercised a
	fresh Core -> L1 -> L2 -> L3 detail publication on an isolated listener.
