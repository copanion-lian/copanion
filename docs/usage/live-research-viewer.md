# Live research exploration viewer

The viewer observes research files read-only. It does not launch training, write
research records, call an LLM, select parents, settle candidates, or change
stopping decisions. Closing the page has no effect on a study.

## Automatic links in Copanion

In a source checkout, research links are enabled by default. Once the active
workspace contains recognized research metadata, Copanion publishes a clickable
**Research progress** message and gives the exact URL to the Agent. The final
reply includes the same link even if the model omits it. Resuming the study
announces the link again and reuses the viewer. No URL or port is Agent-entered.

- **WebUI / HTTP API:** the view is served under
  `/research-view/<source-id>/` on the same origin as the task connection.
  The connected host, forwarded port and ASGI `root_path` are preserved. An
  existing WebUI SSH forward or correctly configured reverse proxy also serves
  the view; there is no separate viewer port to forward.
- **CLI:** an in-process server binds to an available loopback port. Its exact
  address is printed in the conversation. It lives with Copanion and is reused
  for that source. In an SSH shell the link is explicitly labelled server-local;
  the user must forward that port. The server cannot infer the client's local
  forwarding port.
- Discovery checks only the workspace itself, `study/`, `mltrainer/`,
  `experiments/*/`, `*/experiments/*/`, and `problems/*/experiments/*/` for
  `study.json` or `experiment_contract.json`. An experiment's embedded
  `mltrainer/study.json` takes precedence. Distinct experiments get separate
  links. Other layouts can use the manual command below.
- Checks occur at task-step/tool-result boundaries, at most once per three
  seconds, plus a final check. A new study gets its link after its metadata is
  created, rather than before the source exists. Unrelated workspaces get no
  link. Viewer failures log a warning without blocking the research task.

Set `RESEARCH_VIEWER_ENABLED=false` to disable automatic links. Source-checkout
assets under `scripts/demo` and `examples/recommendation/artifacts/replay-src`
must be present; a wheel containing only `src/copanion` does not bundle them.
The view is local to the running Copanion process. After a restart, resuming the
study registers its view again. In API mode, source changes are read when the
browser requests updates; keeping the page open preserves observed history for
ordinary version tables. The viewer inherits the API's access boundary, so an
API exposed beyond localhost needs the same access controls as the WebUI.

## Manual start

Run from the repository root with Python 3.10 or newer. No additional packages
are needed for the viewer.

```bash
# A light study: contains study.json and, once research starts, events.jsonl.
python scripts/demo/live_view.py --source /path/to/experiment/mltrainer

# An ordinary auto-research experiment: contains experiment_contract.json
# and methods/<method_id>/method_versions.json.
python scripts/demo/live_view.py --source /path/to/experiment

# View the existing four-study archive using the same renderer.
python scripts/demo/live_view.py --source examples/recommendation/artifacts/replay/replay-data.json
```

Open the printed localhost address. The default port is 8765; `--port 0` selects
an available port. `--interval 3` controls source checks; the browser requests
updates every three seconds. The source must be one study, one experiment, or
an existing replay archive. Select the light directory explicitly when both
light records and outer version tables describe the same experiment.

`--output /path/outside/research` selects the display-cache directory. By default
it is under the operating system's temporary directory, keyed by source path.
An output inside the selected research directory or this checkout is rejected.
`--once` exports a single `snapshot.json` without starting a server. Keep an
explicit output directory if ordinary version-observation history must survive
temporary-directory cleanup. The process must remain running to observe changes.

The server binds only to `127.0.0.1`. For a study on a remote machine, run the
viewer there and use an SSH local port forward. It serves only its page, two
static assets and `/api/snapshot`; it is not a research-directory file server.
There are no mutation endpoints. This is a local tool, not an authenticated
public hosting service.

## Display behavior

- Pick a comparison group and one dataset/metric. Search/iteration and Full are
  separate; different protocol identities are separate. No sum of differently
  scaled metrics is introduced. Generic plots support higher- and lower-is-better
  metrics, include all displayed scores, and use data-derived ranges.
- A node represents a registered candidate/version, not necessarily a unique
  scientific hypothesis. Light retries and additional dataset/seed cells remain
  on that candidate. Reuse and unchanged recomputations do not add another scored
  exploration event. The first intact success per planned cell follows the
  existing light aggregation rule.
- Solid edges use explicit recorded method parents. Missing parents remain
  unresolved; independent starts remain separate roots. Layout columns are
  structural, not elapsed time. Existing nodes retain positions as children arrive.
- Mint means ever best on the selected comparable scalar metric, including ties.
  The detail evidence also exposes the latest Pareto membership over all metrics
  in that comparison group. These are different concepts. Pareto is computed from
  registered complete vectors, not from large-artifact revalidation.
- The baseline is the first registered original baseline root with a score in the
  selected group. A tuned descendant does not replace it. Without a recorded
  original baseline score, baseline gain is unavailable. Generic gain is a raw
  signed difference, with the metric direction labelled on the plot.
- A launch without a terminal result is labelled "Launched / awaiting result;
  liveness unknown". It is not proof of an alive process. A failure keeps any
  previous valid score. Epoch progress and GPU utilization are not inferred.
- Selecting a node or scrubbing history pauses following. New data is still
  received, while the selection and camera remain stable. "Follow latest" returns
  to the current recorded state. The page shows source-update and connection times
  separately; neither timestamp is a training heartbeat.

## Source coverage and evidence boundaries

**Light.** Reads `study.json`, complete lines in `events.jsonl`, and the small
`result.json` files referenced by result events. Result digests are checked against
the ledger. The pure `research_state.aggregate` and `pareto.nondominated` functions
are reused. The viewer does not import `evolve`, call `Study.context/facts/runs`,
acquire the study's write lock, traverse checkpoints or hash prediction files.
Analysis text is available in node evidence. Pending partial JSONL tails are
retried after more bytes arrive. A malformed complete record, modified registered
result or invalid lineage retains the last complete view and raises a page warning.

**Ordinary auto-research.** Reads the experiment contract and method version tables.
Existing records have no required creation/completion timestamps, and Full can
replace iteration in the same result object. Therefore the viewer caches changes
it actually observes, labelled with observation times. First observations in one
poll are one batch for historical-best colouring, not an invented ranking by file
order. Restarting with the same cache preserves observed iteration results after
Full replacement. Changes overwritten between polls or before the viewer started
cannot be reconstructed. Version Markdown, arbitrary logs and inference artifacts
are not parsed to guess missing history or failures. Such versions remain unscored.

**Archive.** Uses the preserved `meta/nodes/reuse/events` data and existing display
conventions. Loading an archive does not mean its experiments are currently running.
The committed static `index.html`, GIFs and scientific source data are unchanged.
The original `python scripts/demo/build_site.py` still rebuilds the static viewer.

No display claims an independent fresh scientific audit. UCT recommendations or
Memory usage are not inferred from branch shape or recomputed as if they were
historical selections. Missing selection-call evidence is explicitly unrecorded.

## Small display contract

`snapshot.json` is a disposable display projection, not a second research ledger.
For native sources its version 1 structure is:

| Field | Meaning |
| --- | --- |
| `schema_version`, `source_identity`, `sourceKind` | Display version, hashed source identity and adapter |
| `title`, `phase`, `timeBasis` | Source description and timestamp interpretation |
| `nodes` | Stable IDs, explicit parent, hypothesis/intervention, role and provenance |
| `events` | Ordered observations: node ID, kind, source locator, recorded/observed time, status and optional measurement/analysis |
| `definitions` | Comparison identity → dataset/metric → `higher` or `lower` |

A measurement event includes `values`, `comparison`, code revision and source
locator. The HTTP projection returns the chosen metric as the renderer's `score`,
plus available views, revision, update time and any warning. Raw task configuration,
environment variables, executable commands and large artifacts are not exported.

Unchanged sources require file metadata checks only. JSON objects are cached;
JSONL reads continue from the last complete line. New snapshots are atomically
replaced outside the source. HTTP ETags suppress unchanged payloads. The browser
keeps one reduced replay state and applies forward events; it no longer allocates
a complete copied state for every event. Seeking backwards rebuilds that state.

## Main-workflow integration boundary

The runtime publishes links at existing event boundaries; the research workflow
and training code need no viewer calls. The following refinements remain separate:

| Desired capability | Existing evidence | Smallest next step |
| --- | --- | --- |
| Tree, results, basic lifecycle | Native ledger/version tables | Already supported through read-only adapters |
| Read why another parent was chosen | B1 already requires recommendation, actual choice and reason in the pre-implementation version scheme, or a link to native design analysis | Read the relevant existing document sections; do not make the Agent fill another display form |
| Exact historical UCT recommendation / adherence statistics | `Study.context()` returns recommendations but does not persist each call as a structured decision event | If required, automatically capture a compact recommendation snapshot at its existing return point, including source event index and selection parameters; associate the eventual actual parent by stable identity. Keep this optional and fail-soft |
| Show Memory-supported reasoning | Light analysis events and existing method-design notes | Display existing conclusions and citations; do not duplicate or regenerate Memory on every refresh |
| Exact ordinary-workflow event times / overwritten outcomes | Not guaranteed by current version tables | Prefer native run manifests when available; only add automatic event capture at existing registration boundaries if full chronology is required |
| Confirm alive / per-epoch progress | A launch event is insufficient | Read an existing runner status interface if one exists; design any additional heartbeat separately |

Link discovery and notification add no research telemetry, Agent-required fields,
review gates, scheduler jobs, M1/M3 changes, or selection-policy changes.

## Validation

```bash
python tests/test_live_research_viewer.py -v
python -m pytest tests/test_research_viewer_links.py
node --check examples/recommendation/artifacts/replay-src/app.js
```

The standalone tests cover read-only operation, unchanged-source fast paths,
partial writes, tampering and recovery, method/attempt identity, baseline retention,
protocol separation, Pareto direction, missing/cyclic parents, cached observation
history and HTTP allowlisting/ETags. They do not launch experiments or probe PIDs.
Browser validation additionally checks live appends, preserved selection/camera,
metric changes, mobile layout and all four existing archive trajectories.
Link-integration tests cover automatic notification, final-link preservation,
resume/reuse, late-created studies, workspace changes, CLI port allocation,
remote-shell labelling, HTTP origins and proxy prefixes, and viewer failure
isolation. A native Copanion WebSocket smoke check verifies the real event path
and mounted page against existing measured results without rerunning training.
