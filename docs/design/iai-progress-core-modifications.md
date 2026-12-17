# Research IAI: sidecar and steering

The research integration has two separate L1-L4 paths. Both retain the existing
research artifacts, templates, validators and stage ownership. Donor branches
provide interaction and presentation guidance, not a second research workflow.

## Skill ownership

All research callers enter
[iai-l1-core-module](../../skills/iai-l1-core-module/SKILL.md).
L1 selects the planner; callers supply the unresolved decision and source/owner
identity rather than choosing an L2 or widget.

| Layer | Non-blocking progress sidecar | Interactive research steering |
| --- | --- | --- |
| L2: facts and gap diagnosis | [research-progress](../../skills/iai-l2-research-progress/SKILL.md) | [research-topic-scope](../../skills/iai-l2-research-topic-scope/SKILL.md), [research-literature-evidence](../../skills/iai-l2-research-literature-evidence/SKILL.md) |
| L3: semantic contract and presentation | [presentation-design](../../skills/iai-l3-presentation-design/SKILL.md) | [scope-contract-form](../../skills/iai-l3-scope-contract-form/SKILL.md), [evidence-shortlist-review](../../skills/iai-l3-evidence-shortlist-review/SKILL.md) |
| L4: generated UI and transport | [research-progress-renderer](../../skills/iai-l4-research-progress-renderer/SKILL.md) | [auto-research-steering-renderer](../../skills/iai-l4-auto-research-steering-renderer/SKILL.md) |
| Execution after a decision | No report output is merged into research state | [research-steering-execution](../../skills/iai-l3-research-steering-execution/SKILL.md) validates the instruction and restores the original owner |

There are four canonical L3 skills. The five overview profiles and one detail
profile are references inside presentation-design, not six extra activations.
Legacy IAI skill names remain aliases. Progress runs L1 -> L2 -> one L3 -> L4;
there is no profile-skill activation or L3-to-L3 presentation handoff.

### Progress sidecar

1. The host freezes `progress/current.json`, selected research evidence and
   report identity. L2 alone selects report facts and qualifications.
2. L3 loads one profile, emits the full semantic contract, and fills the
   preserved presentation template. L3 cannot supplement facts from live files.
3. L4 generates only the substantive middle modules and publishes through
   `publish_progress_card(report_text, blocks, render_request, content)`.
4. The host assembles the fixed header, Evidence components and action panel.
   Publication does not wait for a user decision.

The separate semantic contract stays in conversation. It does not replace the
presentation JSON, become an extra publication argument, or overwrite the host's
compatibility/action envelope.

Historical Query Details retains the selected report, original free-text
question and original frozen evidence. It creates a separate derived card,
not an update based on the latest workspace. Confirmed Abort and original-text
Suggest are host-dispatched; they do not require another model validation pass.

### Research steering

Scope and evidence decisions use real sandboxed `structured_form` and
`review_list` widgets through `render_html_widget`, not plain-text `ask_human`
substitutes. The primary agent waits for an explicit structured response.

The return path is L4 -> L1 -> the bound L2 -> L3 execution guard -> original
owner. A bound return takes priority over the original unresolved request.
L1 preserves its complete envelope in `state_snapshot.steering_return` and
nonempty `prior_returns`; it must not reopen an answered gap.

Only the restored owner applies validated decisions through its existing
templates. Dismissal, invalid input, transport failure and cancellation are not
approval. Human preferences do not establish scientific validation.
Literature keeps stable Paper IDs in the existing problem-local registry;
dropping a selection never deletes papers, provenance or reading notes.

A directly activated research stage may temporarily suspend for an IAI helper
through its registered orchestrator parent. Entering IAI does not require
completing that stage or starting the entire research pipeline. Helpers
deactivate before the next helper activates, preventing nested owner overlays.

The host assigns each widget presentation a unique `invocation_id`, separate
from the model's stable `widget_id`. Responses, completion events and errors
are bound to that invocation and stream. Reusing a logical widget ID therefore
cannot apply a previous decision to a later form. Reconnect restores the same
pending invocation and re-enables an unacknowledged submission without replacing
its edited form values. Historical completed decisions remain visible.
Steering responses must be finite JSON objects bound to the current invocation.
The host does not enforce model-declared field keys or types.

## Preserved templates and visual design

| Resource | Purpose |
| --- | --- |
| [progress-report.template.md](../../skills/iai-l2-research-progress/templates/progress-report.template.md) | L2 report content; optional 0-3 Milestone, Barriers and Next steps points |
| [presentation-design.template.json](../../skills/iai-l3-presentation-design/templates/presentation-design.template.json) | L3 ordered blocks; string content, format list, organization and emphasis |
| [renderer scripts](../../skills/iai-l4-research-progress-renderer/scripts/) | Original fixed HTML/CSS/JS shell and content-module example |
| [sidecar-presentation](../../skills/iai-l3-presentation-design/references/sidecar-presentation.md) | Six semantic profiles mapped into the research shell |
| [presentation-design-guidance](../../skills/iai-l3-presentation-design/references/presentation-design-guidance.md) | Quantitative comparisons, trends, mechanisms, dependencies and interaction choices |

Sidecar information design follows `dev-inflak`. Steering presentation follows
`copanion-inflak-main-spike`: shared `.iai-*` controls, `--iai-*` theme tokens,
grouped scope forms and responsive evidence ledgers. Active CSS does not need
an `inflak-` prefix. Steering does not use the fixed progress-report shell.

The header, Evidence footer and action controls are template-owned. Only the
middle content is dynamically generated; styles remain scoped to that content.
The original research artifact and stage-progress templates are unchanged.

### What chart testing proves

L3 chooses charts versus tables; L4 implements the selected design in
HTML/CSS/JS. Quantitative charts require supplied, comparable values and units.
The current instructions allow compact tables in ordinary overviews: charts
are supported, but not guaranteed for every report.

An explicit Query Details request can ask for two interactive metric charts and
a mechanism diagram from the selected report's frozen evidence. Verify plotted
geometry and real interactions, not just numerical text or instruction presence:

- Every plotted observation matches the source value, load and unit.
- Both numeric axes map marks and ticks through the same declared scale;
  unequal numeric load intervals must have proportional spacing.
- Hover and keyboard focus expose exact values.
- Series toggles hide and restore the actual lines and point marks together.
  SVG groups require display styles/classes; setting `group.hidden` is
  insufficient.
- Directed diagram connections match documented relationships.
- Negative/inconclusive results, synthetic-data labels and material limitations
  remain visible.

## Runtime file map

| File | Responsibility |
| --- | --- |
| [core/progress_report.py](../../src/copanion/core/progress_report.py) | Generic cadence, persistence, delivery metadata and delegation |
| [tools/progress/report.py](../../src/copanion/tools/progress/report.py) | Primary-agent `report_progress` request |
| [tools/progress/context.py](../../src/copanion/tools/progress/context.py) | Stage-progress parsing and immutable research snapshots |
| [tools/progress/sidecar.py](../../src/copanion/tools/progress/sidecar.py) | Background generation, publication state and derived details |
| [tools/progress/contracts.py](../../src/copanion/tools/progress/contracts.py) | Publication schema and identity validation |
| [tools/progress/transport.py](../../src/copanion/tools/progress/transport.py) | L4 publication capture; legacy action transport is not registered |
| [tools/progress/shell.py](../../src/copanion/tools/progress/shell.py) | Fixed-shell assembly |
| [tools/progress/validation.py](../../src/copanion/tools/progress/validation.py) | Shared generated-markup validation |
| [tools/iai_widget.py](../../src/copanion/tools/iai_widget.py) | Steering tool, explicit human wait and response identity validation |
| [api/server.py](../../src/copanion/api/server.py) | Session/stream ownership, widget invocations, replay and response dispatch |
| [skills/executor/workflow_state.py](../../src/copanion/skills/executor/workflow_state.py) | Research-owner suspension/restoration and helper eligibility |
| [frontend/app.js](../../frontend/app.js), [frontend/styles.css](../../frontend/styles.css) | Sandboxed widget hosts, shared steering styles and persisted UI state |

The planning tool's root schema is provider-compatible. Alternative `steps`
and `step_updates` payloads are validated at runtime rather than through an
unsupported root-level `anyOf`; a missing payload fails without mutating state.

## Test and recording setup

Use the project's configured model/authentication and the `copanion` conda
environment. Do not copy credentials into prompts, recordings or documentation.
Run commands from the repository root.

### Normal cadence

These are the defaults in [config.py](../../src/copanion/utils/config.py):

| Setting | Default |
| --- | --- |
| `PROGRESS_REPORT_AUTO_ENABLED` | `false` |
| `PROGRESS_REPORT_MIN_TASK_SECONDS` | `7200` (2 hours) |
| `PROGRESS_REPORT_MIN_INTERVAL_SECONDS` | `3600` (1 hour) |
| `PROGRESS_REPORT_HEARTBEAT_SECONDS` | `60` |

For an explicitly restored normal server, use:

```bash
conda activate copanion
PYTHONPATH=src \
PROGRESS_REPORT_MIN_TASK_SECONDS=7200 \
PROGRESS_REPORT_MIN_INTERVAL_SECONDS=3600 \
PROGRESS_REPORT_HEARTBEAT_SECONDS=60 \
python -m copanion.main --api --host 127.0.0.1 --port 8000
```

### Temporary live-recording cadence

For a bounded, manually triggered recording, use process-scoped values of `0`,
`3600` and `3600` respectively. Prepare and parse the fixture before calling
`report_progress`. This avoids a timed text-only report consuming the shared
cooldown before research evidence exists. For accelerated timed-path testing,
use `30`, `3600` and `10` instead. Do not edit committed defaults or `.env`.
The long interval prevents repeated overviews from competing with a slow
Query Details generation. Wait for `/health` to be healthy before using the UI;
initialization can take longer than 30 seconds.

Start each fixture through the actual chat UI with synthetic-only instructions:

1. Scope: request the normal L1 route, edit constraints, submit the form and
   verify a validated return reaches the original owner's draft checkpoint.
2. Evidence: create two fictional, abstract-only P1/P2 registry entries through
   the normal research templates; change Keep/Drop, submit and verify both
   registry identities and unverified provenance remain.
3. Progress: prepare a synthetic numeric fixture and exact-schema
   `progress/current.json`, request normal progress, then use the real
   Query Details control to request interactive charts. Do not inject a card,
   fake WebSocket publications or hand-author the displayed chart.

Record the actual browser with Playwright's `record_video_dir`. Retain raw
video, submitted prompts, interaction timestamps and rendered-value checks.
Label mocked measurements as fixtures, not scientific results. Distinguish
scripted unit/browser tests from real-model live runs.

Trim waits only with disclosed chapter selection. Check the exported video
itself at the chart and submission chapters; codec playback, file existence and
numeric DOM checks do not prove that the correct scenes were exported.

After recording, stop only the demo's tasks, verify `/health` has zero active
tasks, stop the demo server and restart with the normal cadence above.
Do not terminate another user's work. Local generated data and recordings
belong under the ignored root `data/` or an external artifact directory,
not in the source commit.

### Focused regression tests

```bash
PYTHONPATH=src python -m pytest -q --reruns 0 \
  tests/test_iai_widget.py tests/test_iai_progress_sidecar.py \
  tests/test_progress_card_frontend.py tests/test_progress_transport.py \
  tests/test_report_shell.py tests/test_research_progress_layers.py \
  tests/test_plan_tool_substantiation.py tests/test_tool_runner.py
```

These cover steering round trips and reconnects, invocation identity, themes
and mobile layout, frozen details, fixed templates, aliases, helper suspension
and planning-schema compatibility.

Broader planning/cadence checks also use
`tests/test_durable_plan_long_horizon.py`,
`tests/test_progress_report_enhancements.py` and
`tests/test_relationship_rituals.py`. The existing
`test_write_task_log_snapshot` in the enhancements module fails on the unchanged
research baseline: its fake agent omits `_session_id`. Keep this unrelated
failure distinct from integration regressions; do not silently mark the full
suite green or alter runtime logging merely to accommodate that fixture.

## Runtime reporting lifecycle

`ProgressReporter` remains in core to share task lifecycle state between explicit
report calls and optional timed reporting. It owns:

- enabling/disabling progress reports;
- top-level-agent enforcement;
- immediate dispatch for agent-decided milestones and barriers;
- first-report floor and cooldown for optional timed reports;
- task reset and finalization suppression;
- markdown report construction and persistence;
- report IDs, download metadata, and delivery telemetry;
- choosing between ordinary text delivery and delegation to the progress manager.

For an accepted report:

1. Build and persist the normal markdown report.
2. Ask `progress_manager.build_context(...)` for a research snapshot.
3. If no supported research stage is active, emit the existing plain report event.
4. If a snapshot exists, ask `progress_manager.schedule(...)` to start asynchronous generation.
5. Emit a preparing event only when scheduling succeeds.
6. If there is no running event loop, fall back to the normal text event rather than creating a pending state that cannot resolve.

### Cadence

The primary agent saves cumulative progress to `progress/current.json`, then calls
`report_progress(milestone="...", trigger="milestone")` for meaningful progress or
`trigger="barrier"` for a material barrier. Persistent critical bugs and prolonged
periods without meaningful progress require barrier reports before resolution.
The call immediately freezes the saved record and evidence and schedules the
report agent asynchronously. Manual reports bypass time floors and cooldowns;
once task finalization starts, further reports are suppressed.

Timed reporting is off by default (`progress_report_auto_enabled=False`). When
explicitly enabled, the heartbeat uses `progress_report_min_task_seconds` (7,200)
and `progress_report_min_interval_seconds` (3,600). A manual report also postpones
the next timed report. The reporter does not classify the stage or choose a
widget when applying cadence.

## Public Tool: `tools/progress/report.py`

`ReportProgressTool` remains a thin, public primary-agent adapter.

It performs only:

- non-empty milestone validation;
- milestone/barrier trigger validation;
- subagent suppression;
- reporter lookup;
- `record_manual_report(...)` invocation;
- correlation of an immediately available report event with the tool result;
- suppression of preparing placeholders, which are transport state rather than assistant content.

It does not know about IAI layers, generated markup, progress cards, stage families, action contracts, or replay.

The existing report-ID correlation mechanism is retained because the tool framework returns text from `execute` and emits UI events later through `stream_events`. Replacing this would require a broader tool-runner event API change unrelated to the progress migration.

## Snapshot Tool-Side Service: `tools/progress/context.py`

`ResearchProgressSnapshotBuilder` owns research-domain facts.

### Stage Resolution

It resolves the active stage from:

1. active `research-*` skill;
2. workflow row with status `doing`;
3. workflow `next_step` during transition gaps.

### Stage Families

It classifies stages into framing, evidence, readiness, experiment, manuscript, or workflow fallback. This remains deterministic host metadata; it does not select an L2 skill. The IAI skills use `stage_family` to reason about the awareness gap.

### Stage Record Validation

`load_stage_progress()` validates:

- 128 KiB maximum;
- schema version and exact active stage;
- allowed stage status;
- achievement/barrier/next-step/detail types;
- barrier severity;
- relative traversal-free evidence and artifact references;
- bounded next steps;
- bounded nested JSON.

Invalid records return `None`; the primary task continues with workflow/runtime fallback facts.

### Snapshot Construction

`build(...)` receives an explicit revision from the publication manager and returns the immutable progress context. It preserves stage-authored findings when available and never parses arbitrary Markdown for scientific results.

## Sidecar Tool-Side Service: `tools/progress/sidecar.py`

### `ProgressSidecarService`

This replaces the deleted core `ProgressSkillFlow`.

It creates a normal child with:

- `read_only=True`;
- `inherit_skills=True`;
- the parent execution context;
- only the transport tool required for that pass.

Publication registers `PublishProgressCardTool`. The service starts at the L1 router and lets skills author every handoff; user actions are host-dispatched.

### `ProgressPublicationManager`

The manager owns generated-card lifecycle state:

- monotonic revisions;
- latest card and immutable context;
- backing report identity/path;
- pending publication IDs;
- background task references;
- details regeneration;
- event delivery through the current execution-context sink.

On task reset it cancels outstanding sidecar tasks, clears pending/card/context state, and resets revisions. This prevents an older task's sidecar from publishing into a newer task.

`schedule(...)` returns `False` when no event loop exists. The core reporter then uses ordinary text fallback.

### Publication Worker

The worker performs one model path only:

```text
immutable stage facts -> L1 -> L2 -> L3 -> L4 -> publish_progress_card
```

The former reporter-level assessment call has been removed. L2/L3/L4 now own fact selection, presentation design and rendering, avoiding duplicate cost and potentially contradictory judgments.

### Details

`request_details(...)` validates ID/revision against the session-supplied card. It uses the latest full context for the current card or reconstructs bounded context from an older card's immutable widget contract.

It then runs the same normal sidecar publication path with a newer revision and requested detail focus.

## Transport Contracts: `tools/progress/contracts.py`

Publication schema and validation live separately from `progress/transport.py` so the transport tool remains a thin sink.

`validate_progress_publication(...)` enforces:

- generated markup safety;
- progress surface and planner identity;
- read-only semantic safety;
- exactly Abort, Suggest, and Request Details;
- widget/snapshot/card identity equality;
- display/card/action revision equality.

## Transport Tools: `tools/progress/transport.py`

### `PublishProgressCardTool`

L4-only capture boundary. It:

1. exposes the publication schema;
2. delegates deterministic validation to `progress_contracts`;
3. deep-copies skill-authored handoffs, semantic contract, rendering payload, and card metadata;
4. records activation telemetry without enforcing trajectory;
5. exposes the publication to `ProgressSidecarService`.

### `ResolveProgressActionTool`

This legacy transport is no longer registered in the progress sidecar. The host
dispatches confirmed Abort and original detail questions without an LLM
validation pass. The IAI progress chain only prepares report content.

## Session Ownership

`_TaskSession` remains the authority for cross-session card lookup and replay.

The API resolves actions against `session.unresolved_progress_card(progress_id)`, then calls `reporter.progress_manager.resolve_action(...)` or `request_details(...)`.

This separation prevents a reporter-global latest card from invalidating an unresolved card restored in another session.

## File-Level Outcome

Core changes after restructuring:

- Modified: `src/copanion/core/progress_report.py`
- Deleted from checkpoint: `src/copanion/core/progress_flow.py`

Consolidated progress package:

- `src/copanion/tools/progress/__init__.py`
- `src/copanion/tools/progress/report.py`
- `src/copanion/tools/progress/context.py`
- `src/copanion/tools/progress/sidecar.py`
- `src/copanion/tools/progress/contracts.py`
- `src/copanion/tools/progress/transport.py`
- `src/copanion/tools/progress/validation.py`
