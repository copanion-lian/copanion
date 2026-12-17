# IAI Progress Migration: Historical Validation Report

> Historical note: this report records the original full-manifest migration on
> 2026-08-21. The current branch intentionally removes non-progress IAI task
> packs and the generic widget bridge. See
> `docs/design/iai-progress-only-cleanup.md` for the current scope and
> recovery procedure.

Last updated: 2026-08-21  
Repository: `aiagent-dev`  
Branch: `dev`

## Executive Summary

The migrated feature uses layered validation rather than trusting generated progress UI or action payloads at one boundary.

Validated areas include:

- Byte identity of the selected IAI skill manifest.
- Stage-owned progress-record parsing.
- Unified compact/detail assessment normalization.
- Generated markup safety.
- Semantic card/action identity.
- Session-scoped replay and stale-action rejection.
- Frontend card authenticity and action-value validation.
- Controlled child-runtime behavior.
- Browser execution of the action bridge.

Current result:

- IAI manifest: **80/80 files byte-identical** to `aiagent` by SHA-256.
- Non-manifest skills: **151 files restored byte-identical** to `aiagent-dev` `dev` HEAD during scope correction.
- Focused progress suite: **59 passed**.
- Dev auto-research/LSM/skill suite: **396 passed, 16 failed** because source-identical stage documents intentionally differ from newer dev test expectations.

## 1. Skill Byte-Identity Validation

### Manifest Definition

The synchronized IAI-related manifest contains:

1. Entire directories:
   - `skills/iai-l0-core-protocol/**`
   - every `skills/iai-*/**` directory present in `aiagent`
2. Progress ownership documents:
   - `skills/auto-research/SKILL.md`
   - `skills/auto-research/progress_contract.md`
3. The 13 source workflow stage instruction files:
   - `research-topic-init/SKILL.md`
   - `research-problem-decompose/SKILL.md`
   - `research-literature-search/SKILL.md`
   - `research-literature-screen/SKILL.md`
   - `research-novelty-check/SKILL.md`
   - `research-method-design/SKILL.md`
   - `research-experiment-design/SKILL.md`
   - `research-code-generation/SKILL.md`
   - `research-experiment-run/SKILL.md`
   - `research-result-analysis/SKILL.md`
   - `research-paper-draft/SKILL.md`
   - `research-review-verification/SKILL.md`
   - `research-latex-export/SKILL.md`

The resulting manifest has 80 files.

### Excluded From Synchronization

The correction explicitly keeps these from `dev` rather than copying the whole source tree:

- Completion criteria.
- Auto-research validation/gate scripts.
- Stage validation scripts.
- RFV smoke fixtures and materializers.
- Dev-only `research-presentation-review` skill and validators.
- Dev-only Azure, research evidence, publication, and environment helpers.
- Unrelated non-IAI skills.

### Verification Method

For every manifest file, SHA-256 of `aiagent/skills/<path>` was compared with `aiagent-dev/skills/<path>`. All 80 matched.

A separate baseline archive of `aiagent-dev` HEAD was used to verify every non-manifest skill file after the correction. All 151 baseline files outside the manifest matched.

This two-manifest check proves both requirements simultaneously:

- selected IAI files equal the source;
- unrelated dev skills were not left overwritten by the initial over-broad mirror.

## 2. Stage Progress Record Validation

Implementation: `ResearchProgressSnapshotBuilder.load_stage_progress()` in
`src/copanion/tools/progress/context.py`.

Checks:

- Maximum file size: 128 KiB.
- JSON object required.
- Schema version must be `1.0`.
- Record stage must equal the active research stage.
- Status must be `in_progress`, `blocked`, `completed`, or `failed`.
- Achievement and barrier must be objects.
- Next steps must be a list; stage detail must be an object.
- Barrier severity must be one of `none`, `risk`, `warning`, `blocking`, or `critical`.
- Evidence and artifact references must be relative and may not contain path traversal.
- Next steps are bounded to three and normalized to allowed states.
- Nested stage detail is bounded by depth, item count, key length, and string length.

Failure policy: invalid stage records are ignored and the reporter falls back to deterministic workflow/runtime context. The primary task does not fail.

Test coverage:

- `test_reporter_preserves_stage_owned_experiment_findings`
- Existing progress reporter enhancement tests.

## 3. Single Sidecar Semantic Pass

The restructuring removes the separate reporter-level LLM assessment. There is
now one model path for progress semantics:

```text
validated stage facts -> Core -> research-progress L1 -> stage-family L2 -> L3
```

The snapshot builder performs deterministic shape, size, path, status, and
severity validation. L1/L2/L3 own semantic selection and presentation. This
eliminates a duplicate model call and removes the possibility that a reporter
assessment disagrees with the skill-authored card.

## 4. Generated Markup Safety Validation

Implementation: `src/copanion/tools/progress/validation.py`.

`validate_generated_widget_request()` enforces:

- `render_mode` is `generated`.
- HTML is non-empty.
- HTML, CSS, and JavaScript each remain below 100,000 characters.
- JavaScript includes the allowed bridge callback name.
- HTML contains no embedded `<script>` or `<style>` tags.
- HTML contains no inline `on*=` event handlers.
- HTML, CSS, and JavaScript contain no remote HTTP(S) URL.

The browser host adds defense in depth:

- iframe sandbox: `allow-scripts allow-forms` only;
- `referrerpolicy=no-referrer`;
- CSP `default-src 'none'`;
- no network source permission;
- no same-origin permission;
- no parent DOM/storage/cookie access.

Tests:

- `test_publish_progress_card_rejects_remote_generated_content`
- Chromium CSP/sandbox assertions in `test_generated_progress_card_is_sandboxed_and_relays_action`.

## 5. Publication Contract Validation

Implementation: `validate_progress_publication()` in
`src/copanion/tools/progress/contracts.py`, delegated to by
`PublishProgressCardTool.validate_input()`.

Validation includes:

- `widget_contract`, `progress_card`, and `render_request` object types.
- Surface `progress_card` and planner `research-progress`.
- Semantic safety requires `read_only=true`, `allow_html=false`, and `allow_script=false`.
- Exactly three action entries.
- Exact action IDs: `abort`, `suggest`, `request_details`.
- Widget ID equals `display.snapshot_id`.
- Card ID equals widget ID.
- Card revision equals display revision.
- Every action revision equals display revision.
- Generated markup passes the safety validator.

The tool records activation telemetry but does not enforce a trajectory. This is intentional: skills own handoffs and routing; transport must not become a second layer engine.

Tests:

- `test_publish_progress_card_captures_generated_contract`
- `test_publish_progress_card_rejects_remote_generated_content`.

## 6. Action-Return Validation

Validation is split across skills, frontend, transport, and server.

### Frontend

Before sending an action:

- Action ID must appear in the semantic contract.
- Contract must return to `iai-l0-core-protocol`.
- Abort requires `confirmed: true`.
- Suggest requires trimmed non-empty text within `max_length`.
- Query Details accepts original question text and an optional focus hint.
- WebSocket must be open.

### Skill Return Path

Actions no longer require an LLM validation pass. Confirmed Abort is handled
by the host. Query Details starts report generation using the original snapshot:

```text
host -> iai-l0-core-protocol -> iai-l1-progress-detail
     -> iai-l2-presentation-design -> iai-l3-progress-renderer
```

L1 writes the answer; it does not approve or reinterpret the user's action.

### Server

The server validates against `_TaskSession.unresolved_progress_card(progress_id)`, not a global latest card.

This prevents cross-session confusion:

- card must belong to the subscribed session;
- card must remain unresolved;
- stale/missing IDs are rejected;
- resolved Abort/Suggest cards cannot be reused;
- Request Details receives the exact session card and revision.

This design fixes the review-discovered blocker where a newer card from session B could invalidate a restored unresolved card from session A.

Tests:

- `test_action_return_uses_l1_then_research_progress_l2`
- `test_unresolved_cards_restore_but_resolved_cards_do_not`
- Chromium action-relay assertion.

## 7. Replay and Revision Validation

`_TaskSession` keeps a bounded 100-card history and a resolved-ID set.

Rules:

- New card events are deep-copied into session history.
- Ordinary sequence replay remains authoritative for recent events.
- Restore events fill gaps when a card is absent from sequence replay.
- Resolved cards are not restored as actionable.
- Old history entries are evicted with matching resolved-state cleanup.
- Frontend ignores a card revision older than the current iframe host revision.
- A newer revision upserts the same progress surface.
- A different report ID creates another surface and disables old actions.

Tests:

- `test_unresolved_cards_restore_but_resolved_cards_do_not`
- `test_generated_progress_upserts_and_ignores_stale_revision`
- Existing WebSocket resilience tests.

## 8. Pending and Duplicate-Message Validation

Preparing events are transport state, not persistent assistant content.

- `ReportProgressTool.stream_events()` suppresses events containing `progress_pending`.
- Frontend `handleHumanResponse()` returns immediately for preparing payloads without a generated card.
- Failed pending events remain eligible for explicit error display.

Tests:

- `test_pending_progress_is_not_persisted_as_plain_text`
- Existing relationship ritual tests.

## 9. Skill and Layer Contract Validation

At migration time, tests required the full source registry to contain:

- planner `research-progress`;
- widgets `progress_timeline`, `evidence_overview`, `readiness_matrix`, `metric_dashboard`, and `readiness_checklist`;
- tools `publish_progress_card` and `resolve_progress_action`.

Those JSON catalogs have since been removed. Current tests validate installed
skills, shared context injection, and actual progress transport behavior.
Non-progress runtime wiring remains absent.

The 13 source research stage documents must reference both:

- `progress_contract.md`;
- `LSM/progress/current.json`.

Controlled child tests verify that card publication uses a normal child configured with `read_only=True` and `inherit_skills=True` and that action returns prompt the required Core/L1 route.

## 10. Validation Test Files Added

| File | Coverage |
| --- | --- |
| `tests/test_progress_transport.py` | Publication shape, remote-content rejection, action transport. |
| `tests/test_progress_card_frontend.py` | Pending suppression, CSP/sandbox, action relay, stale revision. |
| `tests/test_iai_progress_sidecar.py` | Normal child configuration and progress action route. |
| `tests/test_research_progress_layers.py` | Stage contract references, installed skill capabilities, findings preservation, replay resolution, dev presentation-family compatibility. |

## 11. Executed Validation Results

### Byte Identity

```text
verified byte-identical IAI manifest: 80 files
non-manifest dev-identical files: 151
```

### Focused Progress Suite

Command covered migration tests plus reporter, relationship, and WebSocket tests.

```text
59 passed, 1 warning
```

The warning is the existing Pydantic v2 class-based settings deprecation.

### Post-Restructuring Controlled Suite

After moving snapshot construction, sidecar execution, publication state,
details, and contracts out of core, the controlled suite covered progress
layers, sidecar lifecycle, reporter behavior, Chromium rendering, transport,
WebSocket replay, relationship rituals, skill execution, subagent isolation,
and event contracts.

```text
177 passed, 3 warnings
```

The warnings are existing Pydantic deprecations. A repository search found no
remaining import or reference to the deleted `copanion.core.progress_flow`, the
former reporter assessment methods, or reporter-owned assessment state.

### Auto-Research / LSM / Skill Compatibility Suite

```text
396 passed, 16 failed, 3 warnings, 32 rerun
```

The 16 failures are contract drift between source-identical stage documents and newer dev expectations, not failures in generated progress-card runtime:

1. Missing newer workflow retry-budget metadata.
2. Missing newer bounded M1 candidate-portfolio wording.
3. Source workflow has 13 stages and does not include dev's `research-presentation-review` stage.
4. Different LaTeX converter lookup contract.
5. Different environment-manager command wording.
6. Missing newer manager-neutral install placeholder.
7. Missing newer framework-vs-experiment-interpreter wording.
8. Different workspace pattern/control graph.
9. Older result-analysis repair-routing detail.
10. Older method-design next-attempt handoff detail.
11. Missing newer visible contribution-label prohibition.
12. Older scientific sample-size convention text.
13. Missing newer novelty freeze-goal validator wording.
14. Missing newer M1 shared-context routing.
15. Missing newer deterministic BibTeX extractor reference.
16. Missing newer provider authentication inheritance wording.

These cannot be corrected inside the synchronized skill files without violating byte identity. Resolution requires one of two explicit product decisions:

- update `aiagent` source skills to the newer dev contracts, then re-synchronize; or
- revise dev tests/workflow expectations to accept the source contracts.

This migration does neither silently.

### Static Validation

- `node --check frontend/app.js`: passed.
- Python compilation for reporter, snapshot builder, sidecar manager,
  contracts, transport, generated-widget validator, and API server: passed.
- Editor diagnostics for migrated runtime files: no errors.
- `git diff --check`: reports two trailing-whitespace lines in
   `skills/research-latex-export/SKILL.md` (lines 317 and 406). Those bytes are
   present in the authoritative `aiagent` source and are deliberately preserved
   to satisfy byte identity. Diff hygiene passes when that one synchronized file
   is excluded. The source file should be cleaned in `aiagent` first if a fully
   clean `git diff --check` is required, followed by re-synchronization.

## 12. Residual Risks

1. Live-model layer conformance remains model-dependent. Transport intentionally records but does not enforce the activation trajectory.
2. Callback liveness cannot be proven by a callback-name substring check alone; Chromium tests execute the generated bridge to provide behavioral coverage.
3. Source and dev auto-research contracts are materially divergent, as shown by the 16 failures.
4. Live model/provider rate limiting was not exercised in this validation cycle.
5. A full real auto-research run with five-minute card generation, refresh, Suggest, More Details, stale action, and Abort remains a manual integration test.
