# Relationship Rituals

The visible relationship behaviors that make Copanion accountable rather than a
silent black box. Two ship today: **proactive progress reports** (transparency
on long work) and **conflict → apology → repair** (owning genuine mistakes).
Both work in every mode (CLI, API/WebUI, channels) — they are not limited to
companion mode.

---

## Progress reports

On a long-running task Copanion reports meaningful progress and persistent
barriers through an explicit tool call by the primary agent.

### When it fires

There are two triggers:

- **Agent-decided milestone or barrier (default).** The primary agent can
  incrementally maintain `progress/current.json`; file writes alone never
  trigger reporting. When meaningful progress or a material barrier warrants
  notifying the user, it calls `report_progress(milestone="...", trigger="milestone")`
  or uses `trigger="barrier"`. Barriers include critical bugs unresolved after
  sustained attempts and prolonged periods without meaningful progress. Do not
  wait until the bug is fixed or the stage ends. The call freezes the saved record
  and evidence, schedules the report agent, and immediately confirms scheduling.
  The primary task continues while the report agent generates and publishes in
  the background. Manual calls bypass all time floors and cooldowns. Only the
  primary agent reports; subagents return findings to it.
- **Automatic (optional time-based safety net).** Disabled by default; enable
  with `PROGRESS_REPORT_AUTO_ENABLED=true`. Fires once the task qualifies as
  *long-horizon* — elapsed ≥ `PROGRESS_REPORT_MIN_TASK_SECONDS` (default 2h) —
  and at most once per `PROGRESS_REPORT_MIN_INTERVAL_SECONDS` (default 1h).
  A clock heartbeat evaluates the same policy while a long tool is still
  running. Only the top-level agent reports; sub-agents stay silent.

Further reports are suppressed once finalization begins. A completed plan alone
does not prevent an explicit report of a meaningful result.

### What you get

- One substantive push message covering newly completed work, current work,
  next work, elapsed time, and task cost.
- A full Markdown report saved to
  `<task-workspace>/.copanion/progress-reports/`, containing the task, elapsed
  time, step, cost, completed results, current/next work, plan state, and skill
  stages. Set `PROGRESS_REPORT_DIR` to retain a centralized installation-level
  archive instead.
- **A one-click download.** In the WebUI, progress messages include a
  *Download full report* link (served by the `/download` endpoint) so you don't
  have to hunt for the file path.
- **Telemetry.** `events.jsonl` beside the reports records report IDs, trigger,
  suppression/enqueue/delivery status and task cost.
- **Research snapshots.** At a GenUI trigger, the host freezes
  `progress/current.json` and its referenced small UTF-8 text files under
  `<task-workspace>/.copanion/progress-reports/snapshots/`. `index.json` in the
  same report directory records snapshot identities, timestamps, and
  workspace-relative storage paths. Each snapshot contains `current.json`,
  `snapshot.json`, `manifest.json`, and copied `artifacts/`. IAI reads declared
  evidence using its original relative path, mapped to the selected snapshot,
  never to the live workspace. Files over 2 MiB, non-text files, directories,
  and symlinks are not frozen. `PROGRESS_REPORT_DIR` redirects the Markdown
  archive only; research snapshots remain task-local.
- **Historical details.** The host binds every generated card to its source
  snapshot ID and revision. Requesting details, including from a detail card,
  reloads that original snapshot and frozen evidence from disk. A missing
  snapshot blocks the request rather than substituting current workspace data.
- **Suggestions.** Suggest bypasses IAI interpretation. The host queues the
  original user text together with the card's frozen `current.json` and source
  identity for the primary agent. Historical reports remain valid suggestion
  contexts, and submitting a suggestion does not disable the card. Missing
  source snapshots block submission; live workspace data is not substituted.

### Progress Report Configuration

| Env var | Default | Meaning |
|---|---|---|
| `PROGRESS_REPORTS_ENABLED` | `true` | Master switch for progress reports. |
| `PROGRESS_REPORT_AUTO_ENABLED` | `false` | Opt in to timed reporting. |
| `PROGRESS_REPORT_MIN_TASK_SECONDS` | `7200` | Timed reports only: floor before the first report. |
| `PROGRESS_REPORT_MIN_INTERVAL_SECONDS` | `3600` | Timed reports only: cooldown after any report. |
| `PROGRESS_REPORT_HEARTBEAT_SECONDS` | `60` | Timed reports only: policy check interval during long tools. |
| `PROGRESS_REPORT_DIR` | *(auto)* | Defaults to `<task-workspace>/.copanion/progress-reports`. |

---

## Conflict → apology → repair

When you point out that Copanion **genuinely** erred — got the task wrong,
ignored an instruction, or crossed a boundary/core value — it calls the
`acknowledge_and_repair` tool to:

1. Send you a **specific, proportionate** apology (directness-aware — it matches
   your interaction style instead of over-performing guilt).
2. State the **correction** — what it will do differently now.
3. Store a durable **"don't repeat that"** lesson in memory, so the fix persists
   beyond the current task.

It is deliberately **agent-invoked, not an automatic irritation detector.**
Auto-apologizing on every pushback would be reflexive sycophancy — exactly what
the anti-sycophancy layer exists to prevent. Copanion uses this **only** when it
actually erred, never to capitulate on a point where it is correct and you
merely disagree.

### Conflict Repair Configuration

| Env var | Default | Meaning |
|---|---|---|
| `CONFLICT_REPAIR_ENABLED` | `true` | Master switch for the `acknowledge_and_repair` tool. |

---

## How this closes the loop

These behaviors are not just performance — they feed the rest of the system:

- The repair is **remembered** as part of the autobiographical memory.
- The repaired pattern becomes a learned *"don't repeat that"* during offline
  self-evolution.
- Progress-report cadence and feedback inform when to sync next.

This is Pillar 5 (Relationship & Accountability) of the framework vision. See
[Companion Mode](companion.md) for the persistent identity these rituals build
trust on top of.
