# Deep-Think Tool — Implementation Spec

Status: Implemented
Owner: copanion core
Last updated: 2026-06-17

> **Design note (revised).** copanion implements the **Sel.-Action** ("deep
> thinking as a callable action") interface from *"Deliberation on Demand:
> Selective Deep Thinking for Language Agents"* — **not** Anthropic's no-op
> "think" scratchpad. The tool is named **`deep_think`**. Calling it triggers a
> **separate deliberation LLM pass** over the current trajectory that returns a
> compact **memo** appended to context; the long private reasoning is discarded.
> Earlier drafts of this spec described the no-op scratchpad variant; the
> sections below reflect the implemented `deep_think` design.

---

## 1. Background & motivation

### 1.1 What the `deep_think` tool is

The **`deep_think` tool** is a callable action the model can choose **instead of a
normal environment/tool action** when it decides it needs to stop and re-plan.
When invoked, the agent harness runs a **separate, longer private deliberation
pass** (`DTθ(ct)`) with the same backbone model over the agent's task and
trajectory so far. That pass produces two parts:

- a long **`Deep think:`** reasoning section (consolidate progress, reconsider
  assumptions, detect dead ends/loops, plan ahead) — this is **discarded**; and
- a compact **`Response:`** memo (2–5 sentences) — this is **returned as the tool
  result and appended to the agent's context** (`mt+1 = zt`) to guide later turns.

Unlike the short ReAct "Thought" that accompanies each action, `deep_think` is an
explicit, occasional deliberation episode. The model does **not** write the
thought itself inline; the harness performs a fresh reasoning generation (with its
own deliberation system prompt and optional higher `reasoning_effort`) and feeds
only the distilled memo back. This matches the paper's evidence that strong models
benefit most from deliberation exposed as a callable action, used on a
**plan-early, act-then-adapt** rhythm rather than every step.

Reference control-flow (paper, Sel.-Action / Mode 5): the model emits
`Action: deep_think` → no environment transition → `InnerDT(obs, H, memo)` runs →
the memo is injected → the agent re-plans its next real action.


| Concept | When it happens | Who controls it | copanion status |
|---|---|---|---|
| **Extended thinking** | *Before* the model starts generating a response; reasoning happens up front in a provider `thinking` block (Anthropic) or via `reasoning_effort` (OpenAI o-series). | Provider-side, request parameter. | **Already implemented** — see [`llm/thinking.py`](../../src/copanion/llm/thinking.py) (`ThinkingPolicy`) and `agent_reasoning_effort` / `agent_thinking_max_tokens` in [`utils/config.py`](../../src/copanion/utils/config.py). |
| **Adaptive thinking** | Provider decides *whether and how much* to think per request (`thinking: {type: "adaptive"}` + `effort`). | Provider-side, model decides. | **Partially supported** — `ThinkingPolicy.from_config` maps `agent_reasoning_effort=adaptive` to `mode="adaptive"`. |
| **Think tool** | *During* response generation, between tool calls, on the model's own initiative. Reasoning is a normal `tool_use` → `tool_result` exchange in the transcript. | Model decides to call the tool; we expose it. | **Not implemented** — this spec. |

Anthropic's own guidance (Dec 2025 update) is that **extended/adaptive thinking is
preferred in most cases**, but the think tool still wins for:

1. **Tool-output analysis** — carefully processing the result of a prior tool call,
   possibly backtracking.
2. **Policy-heavy environments** — verifying compliance against detailed guidelines.
3. **Sequential decision-making** — long chains where each step builds on the last
   and mistakes are costly.

copanion is exactly this kind of long-horizon, tool-heavy, policy-driven agent
(skills, plans, self-reflection, multi-stage research), so the think tool is a good
fit *in addition to* the existing reasoning-effort knob.

### 1.3 Evidence (why bother)

- τ-bench airline domain: think tool + optimized prompt → **0.570 pass^1** vs **0.370**
  baseline (~54% relative improvement). Think tool alone beat baseline; the big wins
  came from **pairing the tool with domain-specific prompting**.
- τ-bench retail: think tool alone **0.812** vs **0.783** baseline (easier domain
  benefits even without extra prompting).
- SWE-bench: an analogous "brainstorm" think tool contributed to SOTA, ~1.6% isolated
  lift (p < .001).
- Minimal downside: the tool changes nothing unless the model chooses to call it.

### 1.4 Best-practice takeaways that shape this spec

1. **Prompting matters more than the tool.** Put *when/how to think* guidance —
   with **domain examples** — in the **system prompt**, not (only) the tool
   description. Long guidance belongs in the system prompt.
2. **Scope the thought.** Encourage the model to list applicable rules, check
   collected info, verify the planned action complies, and iterate over tool
   results for correctness.
3. **Don't force it.** No `tool_choice` forcing; the model decides. Avoid rewarding
   "empty" thinking.
4. **It's not free.** It costs output tokens + context. Gate it behind config and
   make its output compactable.

---

## 2. Goals / non-goals

### Goals

- Add a first-class `think` tool to copanion that fits the existing `BaseTool`
  pattern and requires **no agent-loop changes**.
- Make it **config-gated** (default on, cheaply disabled).
- Provide **system-prompt guidance with copanion-relevant examples**.
- Render think calls **distinctly** (as reasoning, not a generic tool) across CLI,
  WebUI/API (ACP), and channels (Teams/Feishu).
- Keep it **safe with self-reflection/completion** (the think tool must not become a
  loophole for the auto-skip / "cheat plan" guard) and **friendly to compaction**.

### Non-goals

- Replacing or re-implementing extended/adaptive thinking (already present).
- Persisting thoughts to long-term memory (a thought is transient scratch; it lives
  in the transcript only). A future enhancement *could* let the model promote a
  thought to memory, but that is out of scope here.
- Forcing the model to think (no `tool_choice` coercion).

---

## 3. Design

### 3.1 New tool: `ThinkingTool`

New file: `src/copanion/tools/thinking.py` (Layer C — must not import `core/agent.py`
or `api/`, per [conventions](conventions.md)).

Contract (matches [`BaseTool`](../../src/copanion/tools/base.py)):

| Member | Value / behavior |
|---|---|
| `name` | `"deep_think"` |
| `description` | Explains it runs a separate deliberation pass and returns a planning memo (not an action); lists when to call it. Long guidance also lives in the system prompt. |
| `input_schema` | `create_json_schema(properties={ "focus": create_string_property(description="optional: what to focus the deliberation on") }, required=[])` — **optional single field**; the model can call `deep_think` with no args (the deliberation reads the trajectory itself). |
| `is_read_only` | `True` (no file/state side effects) |
| `is_concurrency_safe` | `False` — it replaces an action and rewrites the plan; never batch/parallelize it. |
| `is_destructive` | `False` |
| `max_result_chars` | `8_000` — the memo is short; keep it inline (never persist to disk). |
| constructor | `DeepThinkTool(deliberate)` — `deliberate(focus) -> memo` is an async callback wired by the harness (the tool stays Layer C, with no LLM/context knowledge). |
| `execute(focus="")` | `return await self._deliberate(focus)` — the memo. |

The heavy lifting lives in the harness callback `Agent._deep_think_deliberate`:

1. Snapshot the current messages via `_prepare_llm_messages()`.
2. Append a `[[DEEP_THINK]]` user instruction (plus optional `focus`).
3. Call the backbone with a dedicated deliberation **system prompt**
   (`_DEEP_THINK_SYSTEM_PROMPT`), **no tools**, and a `deep_think`-specific
   `ThinkingPolicy` (`deep_think_reasoning_effort`).
4. Meter the cost (`_account_llm_cost`).
5. Parse out the `Response:` memo (`_extract_deep_think_memo`), discarding the
   `Deep think:` reasoning. Return the memo (it becomes the `tool_result` →
   appended to context as `mt+1`).

### 3.2 Config additions

In [`utils/config.py`](../../src/copanion/utils/config.py) `Settings`, near the
existing reasoning block (`agent_reasoning_effort` / `agent_thinking_max_tokens`):

```python
# Deep-think tool — Selective Deep Thinking as an Action (Sel.-Action). DISTINCT
# from agent_reasoning_effort (provider-side thinking before every response).
agent_enable_deep_think: bool = True       # Register the `deep_think` tool
deep_think_reasoning_effort: str = "medium" # Inner deliberation effort: disabled|low|medium|high|adaptive
deep_think_inject_prompt: bool = True       # Add system-prompt usage guidance + example
# Rate limit (per-step budget): at most one `deep_think` per this many consecutive
# agent steps. 0 = no constraint. Default 5. Budget starts FULL at each task
# boundary, so the first action of a task may be `deep_think`; the limit only
# spaces out subsequent deliberations (after one at step S, next allowed at S+K).
deep_think_step_window: int = 5
# Surface `deep_think` memos in chat channels (Teams/Feishu). Default
# False — deliberation memos are internal and stay hidden from end users.
deep_think_show_in_channels: bool = False
```

These are read via the existing `get_settings()` and `.env` mechanism. No new
plumbing required.

### 3.3 Registration

Register alongside the other auto-registered built-ins in
[`core/agent.py`](../../src/copanion/core/agent.py) (the block around lines
1180–1330 that does `self.tools[<tool>.name] = <tool>`). Pattern:

```python
# Auto-register think tool — a no-op reasoning scratchpad the model can call
# between tool calls in long, policy-heavy, sequential tasks.
if getattr(settings, "agent_enable_think_tool", True):
    from copanion.tools.thinking import ThinkingTool
    think_tool = ThinkingTool(
        soft_char_cap=getattr(settings, "think_tool_soft_char_cap", 4000),
    )
    self.tools[think_tool.name] = think_tool
```

Placement: register it **early** (before skill/subagent tools) so it appears near
the top of the tool schema. Subagents inherit the same registration path, so they
get the think tool too (desirable — subagents do the deepest sequential work).

### 3.4 Ordering & concurrency

copanion partitions tool calls into parallel (read-only / concurrency-safe) and
serial batches in [`core/tool_runner.py`](../../src/copanion/core/tool_runner.py).
A thought is logically a *sequencing barrier*: "stop and reason **here**, then act."
If it were run in parallel with the writes it's reasoning about, ordering in the
transcript would be ambiguous. Therefore:

- `ThinkingTool.is_read_only → True` (it really has no side effects), **but**
- `ThinkingTool.is_concurrency_safe → False` so it is never reordered/batched with
  other tools. This keeps the thought adjacent to the step it belongs to.

### 3.5 System-prompt guidance (the high-leverage part)

When `think_tool_inject_prompt` is true, append a guidance block to the system
prompt (built in the agent's system-prompt assembly). Keep it copanion-flavored:

```text
## Using the think tool
Before taking a consequential action — or after receiving tool results in a long
or policy-heavy task — call `think` as a scratchpad to:
- List the specific rules / plan-stage requirements that apply right now.
- Check whether you have all required inputs (files, params, prior results).
- Verify the planned action complies with the active skill/plan and the user's ask.
- Sanity-check the last tool result for correctness before building on it.

Use it when: analyzing tool output you might need to backtrack on; following a
multi-stage skill or plan; making sequential decisions where a mistake is costly.
Skip it when: a single tool call or trivial instruction-following is enough.

<example>
Tool returned 3 candidate workspaces.
- Rule: reuse a workspace only if its task hash matches the current task.
- hashes: ws_a=match, ws_b=stale, ws_c=match-but-older.
- Plan: pick ws_a (newest matching), set it active, then resume Stage 2.
</example>
```

> Per Anthropic, **examples drive most of the gain**, especially in policy-heavy
> domains. Skills MAY add their own think examples in their `SKILL.md` (e.g. the
> auto-research skill can show how to think when shortlisting papers). The base
> prompt block is generic; skill-specific examples are layered when a skill is
> active.

---

## 4. Interaction with existing subsystems

### 4.1 Self-reflection / completion (important)

User memory records a known **"cheat pattern"**: the agent creates a 1-step plan
("activate skill"), marks it done, and dumps memory to satisfy completion — caught
by the *auto-skip guard* (partial-execution auto-skip requires at least one numbered
stage to have been visited). The think tool must **not** weaken this:

- A `think` call is **read-only and produces no artifact** → it must **not** count
  as "progress", a visited stage, or evidence for completion.
- Confirm in the completion/reflection signal collection
  ([`core/completion/`](../../src/copanion/core/completion/)) that `think` is
  excluded from any "did the agent take a substantive action?" check. It should be
  treated like other no-op/inspection tools (akin to a memory read), not like a
  state-changing action.
- Do **not** let repeated `think` calls reset the no-progress / stall watchdog. If a
  stall heuristic counts "turns since last side-effecting tool", `think` should be
  neutral (neither resets nor trips it). Recommended: add `think` to the same
  "non-substantive tool" set already used for memory/inspection tools, if one
  exists; otherwise key the watchdog off `is_read_only`/artifact-production rather
  than raw tool-call count.

### 4.2 Context compaction

Thoughts are ephemeral scratch and should be cheap to evict:

- Because `execute` returns only a short ack, the `tool_result` is already tiny.
- The `tool_use` arguments (the actual thought) live in an assistant message. The
  microcompact / poll-collapse pipeline
  ([`core/compaction/`](../../src/copanion/core/compaction/)) should be allowed to
  compress **older** think exchanges aggressively (they're reasoning, not
  recoverable data). Add `think` to the set of tools whose old outputs are
  preferentially compacted, similar to watchdog/heartbeat polls.
- Keep the **most recent** think block verbatim (it likely informs the next step),
  consistent with the existing `keep_recent` policy.

### 4.3 Token accounting

Think tokens are ordinary output/input tokens (unlike provider `reasoning_tokens`,
which are tracked separately in
[`utils/token_tracker.py`](../../src/copanion/utils/token_tracker.py)). No new
accounting needed; the cost shows up in normal in/out token counts. Optionally, emit
a per-tool counter so we can measure how often `think` is used and whether it helps.

### 4.4 Skills

Skills can opt into richer think guidance by adding a short "How to think in this
skill" section with one worked example to their `SKILL.md`. No code change — it
flows through the existing skill-prompt injection.

---

## 5. Surface / UI adjustments

The think tool flows through the **existing** `tool_start` / `tool_result` /
`tool_error` event stream (see [`core/tool_events.py`](../../src/copanion/core/tool_events.py)),
so it works everywhere with zero changes. But because a thought is *reasoning, not an
action*, every surface should render it **distinctly** — closer to the existing
ephemeral "thinking" affordance than to a normal tool row. The thought text is read
from `tool_input.thought`; the `tool_result` ack is not shown.

### 5.1 CLI ([`cli/rendering/rich_renderer.py`](../../src/copanion/cli/rendering/rich_renderer.py))

The renderer already has a "thinking" spinner concept (used while the LLM is
generating). For `tool_start`/`tool_result` where `tool_name == "think"`:

- **Do not** show the normal `⠹ think · …` spinner row or a `✓ think | Recorded…`
  result row (that's noise).
- Instead render the thought as a dim, prefixed block, e.g.:

  ```
  💭 thinking: pick ws_a (newest matching), set active, resume Stage 2
  ```

  - Use the existing dim/secondary style used for ephemeral status.
  - Truncate to one or two lines with the existing preview helper; full text is in
    the transcript / `--verbose`.
- The post-tool spinner transition logic (which flips to "thinking" once a batch
  drains) is unaffected — `think` results just don't add a checkmark row.

Implementation: special-case `tool_name == "think"` at the top of the
`tool_start`/`tool_result` branches in `render_event`, route to a small
`_render_thought(event)` helper, and `return` early so the generic tool rendering is
skipped.

### 5.2 WebUI / API — ACP ([`api/acp_routes.py`](../../src/copanion/api/acp_routes.py))

`_agent_event_to_trajectory` converts internal events to `MessagePart` +
`TrajectoryMetadata`. Add a branch so `think` maps to a **reasoning** trajectory part
rather than a tool part:

- For `tool_start` with `tool_name == "think"`: emit a part carrying the thought as
  `metadata.message` (the same shape already used for the `thinking` event type at
  the top of that function), and set a discriminator (e.g.
  `metadata.kind = "thought"` or reuse the existing `thinking` content channel) so
  the frontend renders it in the reasoning/▷-collapsible lane.
- Suppress the `tool_result` ack for `think` (return `None`) to avoid an empty tool
  row.
- SSE endpoint (`/runs/{run_id}/events`) needs no change — it forwards whatever
  parts we emit.

Frontend ([`src/copanion/ui/`](../../src/copanion/ui/)): render `kind == "thought"`
(or the reasoning channel) as a **collapsible, muted "💭 Thinking" block**, visually
grouped with the step it precedes — *not* as a tool-call card. Collapsed by default,
expandable. This mirrors how chat UIs show model reasoning.

### 5.3 Channels — Teams / Feishu ([`channels/manager.py`](../../src/copanion/channels/manager.py))

`_send_chunked` routes stream events into platform messages. Thoughts are usually
**internal** and should not spam end-user chats:

- **Default (recommended): suppress `think` events** in channel output, or fold them
  into a collapsed "reasoning" affordance where the platform supports it:
  - **Feishu**: optionally a small interactive card field "💭 reasoning" (collapsed),
    or drop entirely.
  - **Teams**: an Adaptive Card `Container` with `isVisible:false` toggle, or drop.
- Add a config knob `think_tool_show_in_channels: bool = False` so operators can
  opt in for debugging/transparency.
- Whatever the choice, channels must keep respecting platform length limits (already
  handled by `_send_chunked`).

### 5.4 Summary of per-surface treatment

| Surface | Default treatment of `deep_think` |
|---|---|
| CLI | `deep thinking…` spinner during the call; `🧠 deep think → <memo>` dim line on result. |
| WebUI/API (ACP) | Start suppressed; memo on result as a collapsible muted reasoning block (`thought=True`). |
| Teams / Feishu | Hidden by default; opt-in memo via `deep_think_show_in_channels`. |

---

## 6. Testing plan

Unit:
- `ThinkingTool` returns `is_read_only=True`, `is_concurrency_safe=False`, `name="think"`.
- `validate_input` rejects empty/whitespace; accepts normal text; warns over soft cap.
- `execute` returns a short ack; never raises on long input.
- Schema shape (`thought` required; free-form, single field).

Integration:
- With `agent_enable_think_tool=False`, the tool is absent from the schema.
- A scripted transcript with a `think` call streams `tool_start`/`tool_result`
  events and does **not** advance plan/completion state (guard against the cheat
  pattern in §4.1).
- Compaction preferentially compresses old `think` exchanges, keeps the latest.

Surface rendering:
- CLI renders the dim thought line and suppresses the result checkmark.
- ACP maps `think` to a reasoning/thought part and suppresses the ack.
- Channel manager hides `think` by default; shows it when
  `think_tool_show_in_channels=True`.

Behavioral (optional, manual): a long policy-heavy task (e.g. workspace selection +
multi-stage skill) with the tool on vs. off, comparing correctness/consistency.

---

## 7. Rollout / phasing

1. **Phase 1 — core tool**: `ThinkingTool`, config flags, registration, unit tests.
   Tool works end-to-end via generic tool rendering (functional but not pretty).
2. **Phase 2 — prompt guidance**: system-prompt injection + one generic example;
   verify the model actually calls it on hard tasks.
3. **Phase 3 — surface polish**: CLI dim rendering, ACP reasoning mapping + frontend
   collapsible, channel suppression/config.
4. **Phase 4 — safety/compaction**: confirm completion/stall guards treat `think` as
   non-substantive; wire `think` into compaction's preferential-compress set.
5. **Phase 5 — skill examples**: add think examples to high-value `SKILL.md`s
   (auto-research shortlisting, etc.).

Each phase is independently shippable; Phase 1 alone is safe (minimal downside).

---

## 8. Resolved decisions (was: open questions)

> Note: §§2–7 below were written for the earlier no-op "think" scratchpad and
> still use that name. The implemented design is the `deep_think` Sel.-Action
> tool (see the design note at the top and §§1.1, 3.1–3.3, 5.4, 9). The
> behavioral decisions in this section carry over to `deep_think`.

- **Promote-to-memory? — NO.** The deliberation memo is a tool result / transient
  context entry; it is never promoted to long-term memory. (Decision: memo lives
  in the transcript only.)
- **Per-step budget? — YES, implemented.** Config `deep_think_step_window` (= K).
  **Default `5`**; `0` means no constraint. When K>0, at most one `deep_think` is
  allowed per K consecutive agent steps (after one at step S, the next is allowed
  at step S+K). **The budget starts full at each task boundary**, so the first
  action of a task may be `deep_think` (early planning) regardless of K. Enforced
  in the harness (`Agent._deep_think_rate_limit_skip`, called from
  `_execute_tool`): a rate-limited call is skipped with a short note returned as
  the tool result (no inner LLM call), recorded as a no-op. The marker resets at
  task boundaries (loop reset + task-anchor detection).
- **Effort coupling — KEEP BOTH.** `deep_think` (with its own
  `deep_think_reasoning_effort` for the inner pass) and `agent_reasoning_effort`
  (provider-side thinking before every response) remain independently available;
  they target different moments (model-invoked deliberation vs. pre-response). No
  default change.

---

## 9. File-touch checklist (as implemented)

| File | Change |
|---|---|
| `src/copanion/tools/thinking.py` | **rewritten** — `DeepThinkTool` (thin; calls injected `deliberate` callback). |
| `src/copanion/utils/config.py` | `agent_enable_deep_think`, `deep_think_reasoning_effort`, `deep_think_inject_prompt`, `deep_think_step_window`, `deep_think_show_in_channels`. |
| `src/copanion/core/agent.py` | register `DeepThinkTool`; `_deep_think_deliberate` (inner LLM pass), `_DEEP_THINK_SYSTEM_PROMPT`, `_extract_deep_think_memo`, `_build_deep_think_policy`; `_deep_think_rate_limit_skip` + guard; exclude `deep_think` from completion `action_count`/trajectory. |
| `src/copanion/core/agent_loop.py` | reset deep-think budget at task start. |
| `src/copanion/core/agent_prompt_mixin.py` | `_append_deep_think_guidance` injects when/how-to + example. |
| `src/copanion/core/agent_planning_mixin.py` | add `deep_think` to `_detect_repetitive_actions` SKIP_TOOLS. |
| `src/copanion/cli/rendering/rich_renderer.py` | `deep thinking` spinner on start; `_render_deep_think_memo` on result. |
| `src/copanion/api/acp_models.py` | `thought: bool` on `TrajectoryMetadata`. |
| `src/copanion/api/acp_routes.py` | suppress `deep_think` start; memo on result as thought part. |
| `src/copanion/channels/manager.py` | `_make_thought_emitter` + opt-in memo (gated by `deep_think_show_in_channels`). |
| `skills/research-literature-screen/SKILL.md` | skill-specific `deep_think` example. |
| `tests/test_think_tool.py` | tool contract, deliberate wiring, memo parser, rate limit, ACP rendering. |

> Compaction: no poll-collapse change — `think` returns only a tiny ack, and its
> thought content lives in assistant `tool_use` args already covered by the
> existing autocompact tier. The minimal-footprint design supersedes the
> earlier proposal to add `think` to a preferential-compress set.
