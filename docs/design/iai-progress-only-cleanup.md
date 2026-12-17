# IAI Progress-Only Cleanup and Recovery

Date: 2026-08-24

Source snapshot: `dev-inflak` at `034dfbb`

## Goal

Keep only asynchronous auto-research progress cards. Remove:

1. research steering widgets for Topic Scope and Evidence Shortlist;
2. general IAI task packs for writing, image generation/editing, SVG,
	collage, and evidence generation;
3. the generic blocking generated-widget runtime used by those task packs.

## Retained Progress Stack

- Core: `iai-l0-core-protocol`, now a progress-only router.
- L1: `iai-l1-progress-report` and `iai-l1-progress-detail` write Markdown content.
- L2: `iai-l2-presentation-design` organizes both report modes using shared
  information-type references.
- L3: `iai-l3-progress-renderer`.
- Publication: `publish_progress_card`; user actions are dispatched by the host
  without an LLM approval pass.
- Runtime: progress snapshot construction, read-only sidecar execution,
  generated-markup validation, progress-card persistence/replay, stale-revision
  checks, action resolution, and the dedicated progress iframe host.
- Stage ownership: all auto-research stages continue writing
  `LSM/progress/current.json` under `progress_contract.md`.

## Removed Research Steering

- L1 planners: `research-topic-scope`, `research-literature-evidence`.
- L2 widgets: `scope-contract-form`, `evidence-shortlist-review`.
- L3 renderer: `iai-l3-auto-research-steering-renderer`.
- Topic Init and Literature Screen steering gates, owner restoration logic,
  decision artifacts, and `LSM/steering_context.json` fixture scaffolding.

Topic Init and Literature Screen themselves remain. They transition normally
and still publish progress records.

## Removed General IAI Packs

- L1 planners for writing draft/revision, image generation/editing, SVG object
  editing, collage composition, and evidence generation.
- Their 39 non-progress L2 interaction primitives.
- Generic L3 widget renderer.
- Full non-progress planner/widget/tool registry entries.

The shared `skills/iai-l0-core-protocol/SKILL.md` defines the current
research-progress workflow. Unused generic authoring contracts have been removed;
runtime input and output requirements remain in the active layer skills.

The pre-existing `text2image` and `image2text` tools remain because they are
shared, non-IAI capabilities. Auto-research paper generation directly uses
`text2image`; removing it would break the retained research workflow.

## Removed Generic Widget Runtime

- `RenderHtmlWidgetTool` and its bootstrap registration.
- Per-session blocking widget futures, request history, restore events, and
  `widget_response` WebSocket handling.
- Frontend `widget_request`/`widget_return` dispatch, generic iframe builder,
  host state, and generic widget CSS.
- Generic widget bridge tests.

The dedicated progress-card path remains independent: it uses
`progress_action_response`, progress-card history, and progress iframe hosts.

## Recovery

The complete pre-cleanup implementation is preserved by Git at `034dfbb`.

The safest full recovery after this cleanup is committed is to revert the
cleanup commit on a new branch. That restores deleted files and shared-file
hunks together without reconstructing boundaries manually:

```bash
git switch -c feature/iai-general-recovery
git revert <progress-only-cleanup-commit>
```

For selective recovery from the source snapshot:

1. Restore exclusive skill files from `034dfbb` with
	`git restore --source=034dfbb -- <paths>`.
2. Restore `src/copanion/tools/iai_widget.py` and register
	`RenderHtmlWidgetTool` in `bootstrap.py`.
3. Restore `_TaskSession` generic widget request/history methods and the
	`widget_response` WebSocket branch in `server.py`.
4. Restore the generic widget host and CSS in `frontend/app.js` and
	`frontend/styles.css`.
5. Add the desired skills and matching Core routes, and register any actual
	tools in Python. The former JSON catalogs have been removed.
6. For research steering, also restore the owner-stage gates in
	`research-topic-init` and `research-literature-screen` plus smoke-fixture
	decision/context generation.

Because Core is shared, selective recovery must merge its instructions rather
than overwrite the progress-only workflow.
