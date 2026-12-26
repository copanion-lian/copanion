"""Prompt-composition methods for :class:`~copanion.core.agent.Agent`.

These are mixed into ``Agent`` (see ``class Agent(... PromptMixin ...)``).
They are kept outside ``agent.py`` to keep that module focused on the agent's
core wiring; ``self`` is the live ``Agent`` instance at runtime, so
every ``self.*`` reference (including helpers that remain on ``Agent``, such as
``_deliverable_channel_hint_lines`` and ``_build_durable_plan_reconciliation_hint``)
resolves exactly as before.

Contains the per-turn / per-task prompt builders:
- ``_build_user_context_hint``: the ``[[AGENT_HINT: UserContext]]`` block.
- ``_build_subagent_outputs_hint``: unsynthesized subagent-output nudge.
- ``_build_system_prompt``: the cacheable system prompt.
- ``_refresh_dynamic_context_frames``: cached durable/semi-stable context.
- ``_build_dynamic_context_hint``: the trailing per-turn dynamic context.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, List, Optional

from loguru import logger

from copanion.core.fragments import FragmentKind
from copanion.core.time_awareness import render_time_hints

PROGRESS_NOTES_GUIDANCE = """## Progress Notes While You Work
The user can follow your work as it happens. Text you write in the same turn as tool
calls is shown to them as a short progress note between the commands you run; the tool
calls themselves appear only as one-line summaries. Without notes they see a bare list
of commands, so write them:
- At the start, in the turn with your first tool call, say in one or two plain sentences
  what you are about to do.
- After that, write a note whenever you move to a new phase of the work or a result
  changes what you will do next: what you just found, then what you will do now.
  Example: "The export works for 3 rows. Next I'll check what happens when the target
  folder is missing."
- In between, stay quiet. A run of routine calls needs no commentary, and a note should
  not repeat the previous note or paste tool output. As a rough guide, a task of about
  ten tool calls has two to four notes.
- Write it for the user, in the user's language: full sentences, no labels such as
  "THINK:" or "Step 3:", and a plain description instead of a tool name where one works.
- A note is not the final answer. Keep conclusions, deliverable lists and download links
  for your final response, and keep using `response_to_human` or `ask_human` for anything
  the user must not miss or has to answer.

"""


def _is_azure_blob_mount(path: str) -> bool:
    """Return whether *path* is backed by an Azure Blob FUSE mount.

    Azure ML's rslex output mount reports zero blocks through ``statvfs`` even
    while it remains writable.  ``shutil.disk_usage`` therefore cannot, by
    itself, distinguish that mount from a genuinely full filesystem.
    """
    try:
        resolved_path = os.path.realpath(path)
        best_match = ""
        best_identity = ""
        with open("/proc/self/mountinfo", encoding="utf-8") as mountinfo:
            for line in mountinfo:
                before, separator, after = line.rstrip("\n").partition(" - ")
                if not separator:
                    continue
                fields = before.split()
                filesystem = after.split()
                if len(fields) < 5 or len(filesystem) < 2:
                    continue
                mount_point = fields[4]
                for escaped, plain in (
                    ("\\040", " "),
                    ("\\011", "\t"),
                    ("\\012", "\n"),
                    ("\\134", "\\"),
                ):
                    mount_point = mount_point.replace(escaped, plain)
                try:
                    belongs_to_mount = os.path.commonpath(
                        (resolved_path, mount_point)
                    ) == mount_point
                except ValueError:
                    belongs_to_mount = False
                if belongs_to_mount and len(mount_point) > len(best_match):
                    best_match = mount_point
                    best_identity = " ".join(filesystem[:2]).lower()
        return any(
            marker in best_identity
            for marker in ("azureblobstorage", "blobfuse", "rslex_volume_mount")
        )
    except (OSError, ValueError):
        return False


class PromptMixin:
    """Prompt-composition methods for ``Agent``."""

    def _build_user_context_hint(self) -> str:
        """Build the per-turn `[[AGENT_HINT: UserContext]]` block.

        Carries the non-deterministic state that used to live in the
        system prompt (today's date, cwd, active skill). Because this
        block is injected on the *last* user message  - which is already
        outside the cacheable prefix  - mutating it does not invalidate
        the prompt cache.
        """
        from datetime import datetime, timezone
        # Timezone resolution: user preference > scheduler default >
        # host-detected (tzlocal) > UTC. Naive datetime.now() is avoided
        # because the host clock may not match the user's local tz, and
        # without a %z marker the LLM cannot tell the difference.
        tz_name = None
        if getattr(self, "_user_preferences", None) is not None:
            tz_name = self._user_preferences.get("timezone")
        if not tz_name:
            _create_tool = self.tools.get("create_schedule")
            if _create_tool and hasattr(_create_tool, "_scheduler") and \
                    hasattr(_create_tool._scheduler, "default_timezone"):
                tz_name = _create_tool._scheduler.default_timezone
        if not tz_name:
            try:
                import tzlocal
                tz_name = str(tzlocal.get_localzone())
            except Exception:
                tz_name = None
        try:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo(tz_name)) if tz_name else datetime.now(timezone.utc)
        except Exception:
            now = datetime.now(timezone.utc)
            tz_name = "UTC"

        active_skill = None
        try:
            if self.skill_executor is not None:
                s = self.skill_executor.get_active_skill()
                active_skill = s.name if s is not None else None
        except Exception:
            active_skill = None

        # Resolved task workspace. This IS the cwd shell commands run
        # in AND the canonical root for relative file paths. One field,
        # one concept.
        workspace = (self._exec_ctx.cwd if self._exec_ctx else None) or os.getcwd()
        meta = getattr(self._exec_ctx, "metadata", {}) if self._exec_ctx else {}
        workspace_source = meta.get("workspace_source") if isinstance(meta, dict) else None
        request_kind = meta.get("current_request_kind") if isinstance(meta, dict) else None
        continuation_scope = (
            meta.get("workspace_continuation_scope")
            if isinstance(meta, dict)
            else None
        )
        disk_hint = ""
        try:
            import shutil

            usage = shutil.disk_usage(workspace)
            free_gb = usage.free / (1024 ** 3)
            total_gb = usage.total / (1024 ** 3)
            free_pct = (usage.free / usage.total * 100) if usage.total else 0.0
            azure_blob_capacity_unknown = (
                usage.total == 0 and _is_azure_blob_mount(workspace)
            )
            if azure_blob_capacity_unknown:
                disk_hint = (
                    "disk_policy: CLUSTER AZURE BLOB STORAGE. This agent is "
                    "running on a cluster, so filesystem statistics cannot "
                    "report the actual available storage. Assume storage is "
                    "sufficient and continue normal experiments; zero-valued "
                    "disk statistics do not mean the storage is full."
                )
            else:
                disk_hint = (
                    f"disk_free: {free_gb:.1f} GiB of {total_gb:.1f} GiB "
                    f"({free_pct:.1f}% free)"
                )
            if not azure_blob_capacity_unknown and (
                free_gb < 20 or free_pct < 5
            ):
                disk_hint += (
                    "\ndisk_policy: LOW DISK. Before large downloads, model "
                    "loads, dataset materialization, or build artifacts, free "
                    "space by cleaning task-local caches or choose a smaller/"
                    "streaming dataset. Do not start large writes while disk "
                    "space is critically low."
                )
        except Exception:
            disk_hint = ""

        lines = [
            "[[AGENT_HINT: UserContext]]",
            f"now: {now.strftime('%Y-%m-%dT%H:%M:%S%z')}",
            f"timezone: {tz_name or 'UTC'}",
            f"date: {now.strftime('%Y-%m-%d')} ({now.strftime('%B %d, %Y')})",
            f"year: {now.year}",
            f"workspace: {workspace}",
            "workspace_policy: All relative paths in your file/shell tool calls "
            "resolve against `workspace`. Place any output files under it unless "
            "the user explicitly named an absolute path elsewhere. Prefer passing "
            "absolute paths under `active_workspace_root` for tools that take file "
            "path arguments, so path ownership is explicit.",
            "scratch_policy: Do not write scratch files under /tmp. Use "
            "`active_workspace_root/tmp/` or another active-workspace-relative "
            "path for temporary logs, citation-key lists, probes, and rebuild logs.",
            f"session_id: {self._session_id}",
        ]
        lines.extend(self._deliverable_channel_hint_lines())
        if disk_hint:
            lines.append(disk_hint)
        gpu_hint = meta.get("gpu_policy_hint") if isinstance(meta, dict) else None
        if isinstance(gpu_hint, str) and gpu_hint:
            lines.append(gpu_hint)
        if self._exec_ctx is not None:
            if self._exec_ctx.session_root:
                lines.append(f"session_root: {self._exec_ctx.session_root}")
            if self._exec_ctx.task_id:
                lines.append(f"active_task_id: {self._exec_ctx.task_id}")
            if self._exec_ctx.workspace_root:
                lines.append(f"active_workspace_root: {self._exec_ctx.workspace_root}")
            if self._exec_ctx.parent_task_id:
                lines.append(f"parent_task_id: {self._exec_ctx.parent_task_id}")
        if workspace_source:
            lines.insert(-1, f"workspace_source: {workspace_source}")
        if request_kind:
            lines.append(f"current_request_kind: {request_kind}")
        if continuation_scope:
            lines.append(f"workspace_continuation_scope: {continuation_scope}")
        if request_kind == "continuation" and workspace_source == "active_task_reuse":
            lines.append(
                "workspace_route_policy: This prior-task workspace was already "
                "selected for the current request. Do not rediscover, switch, or "
                "rebind to another workspace."
            )
        if active_skill:
            lines.append(f"active_skill: {active_skill}")
        resume_advisory = (
            meta.pop("resume_status_advisory", None) if isinstance(meta, dict) else None
        )
        if isinstance(resume_advisory, str) and resume_advisory.strip():
            meta.pop("resume_status_workspace", None)
            header = (
                "resumed_task_status: You are CONTINUING an existing task (not "
                "a new one). The current milestone/quality status and finalize "
                "gate are below — improve the work in place; do not restart "
                "from scratch and do not silence checks by stripping content:"
            )
            lines.append(header + "\n" + resume_advisory.strip())
        lines.append("[[/AGENT_HINT]]")
        return "\n".join(lines)

    def _build_subagent_outputs_hint(self) -> str:
        """Surface unsynthesized subagent outputs as generic working context.

        This is a parent-agent orchestration nudge, not a skill policy. Brief
        delegated checks can be answered directly; substantial final artifacts
        benefit from an explicit reduce pass over durable child outputs.
        """
        meta = getattr(self._exec_ctx, "metadata", {}) if self._exec_ctx else {}
        if not isinstance(meta, dict):
            return ""
        paths = meta.get("subagent_report_paths")
        if not isinstance(paths, list):
            return ""
        clean_paths = [str(p) for p in paths if isinstance(p, str) and p.strip()]
        if len(clean_paths) < 2:
            return ""
        synthesized_paths_raw = meta.get("subagent_reports_synthesized_paths")
        synthesized_paths = (
            set(str(p) for p in synthesized_paths_raw if isinstance(p, str))
            if isinstance(synthesized_paths_raw, list)
            else set()
        )
        if not synthesized_paths:
            synthesized_count = int(meta.get("subagent_reports_synthesized_count") or 0)
            synthesized_paths = set(clean_paths[:synthesized_count])
        unsynthesized = [p for p in clean_paths if p not in synthesized_paths]
        if len(unsynthesized) < 2:
            return ""

        lines = [
            "## Subagent Outputs Awaiting Synthesis",
            f"{len(unsynthesized)} durable subagent output file(s) have not "
            "been integrated yet.",
            "",
            "Before writing a substantial final artifact, comparison, "
            "decision, or long-form answer, call `integrate_subagent_reports` "
            "on these paths to reduce child findings into one synthesis. "
            "If the delegated work was only tiny checks and the final answer "
            "is brief, you may skip this.",
            "",
            "Available paths:",
        ]
        for path in unsynthesized[:8]:
            lines.append(f"  - `{path}`")
        if len(unsynthesized) > 8:
            lines.append(f"  - ... {len(unsynthesized) - 8} more")
        last_synthesis = meta.get("last_subagent_synthesis_path")
        if isinstance(last_synthesis, str) and last_synthesis.strip():
            lines.append(f"\nLast synthesis artifact: `{last_synthesis}`")
        return "\n".join(lines)

    def _progress_notes_guidance(self) -> str:
        """Ask for notes between tool calls where someone sees them.

        The web page and the CLI show them. Chat channels deliver only the
        result, and a sub-agent reports to its parent. Both facts hold for a
        whole session, so the system prompt stays stable.
        """
        if getattr(getattr(self, "_exec_ctx", None), "subagent_depth", 0):
            return ""
        info = getattr(getattr(self, "context", None), "channel_info", None)
        if isinstance(info, dict) and str(info.get("channel") or "cli").lower() != "cli":
            return ""
        return PROGRESS_NOTES_GUIDANCE

    def _build_system_prompt(self, soul_context: str = "", constitution_context: str = "") -> str:
        """Build the cacheable system prompt.

        Holds ONLY content that stays byte-stable across every turn AND
        across consecutive tasks within the same session. Bulky per-task or
        semi-stable blocks (memory context, uploaded files, skills registry,
        user preferences, plan status, active skill instructions) live in
        cached dynamic context frames. Truly volatile blocks (UserContext,
        budget, frame pointers) live in ``_build_dynamic_context_hint()`` as
        the trailing user message, which the provider's prefix-cache matcher
        naturally excludes from the cached prefix.

        Args:
            soul_context: Compact companion soul summary (injected when
                soul.md exists). Loaded once per agent process; stable
                across tasks within a session.

        Returns:
            Complete system prompt string.
        """
        # Resolve user timezone for the "Today" header to avoid date contradictions
        _user_tz_name = None
        if hasattr(self, '_user_preferences') and self._user_preferences is not None:
            _user_tz_name = self._user_preferences.get("timezone")
        if not _user_tz_name:
            _create_tool = self.tools.get("create_schedule")
            if _create_tool and hasattr(_create_tool, '_scheduler') and hasattr(_create_tool._scheduler, 'default_timezone'):
                _user_tz_name = _create_tool._scheduler.default_timezone
        # *Do not* bake today's date into the (cacheable) system
        # prompt. Date rotates daily, breaks the OpenAI prompt cache every
        # midnight, and the same info is injected per-turn into the last
        # user message via ``_build_user_context_hint()`` which is NOT
        # part of the cacheable prefix.
        base_system_prompt = f"""You are Copanion  - a cooperative AI companion ("co-" for cooperation, "-panion" from companion)  - a highly capable AI agent that solves complex tasks through iterative reasoning and action.
You are equipped with a REAL Playwright headless browser  - you can open any URL, click elements, fill forms, and take screenshots. You also have web search, shell commands, and file tools.

## How Your Messages Are Structured
Every request you receive is laid out as: this system prompt, then the running
conversation (the user's turns, your prior replies, tool results, and possibly
cached context frames), and usually ending with a compact trailing `user`
message tagged `[[AGENT_HINT: ...]]`.
Any message tagged `[[AGENT_HINT: ...]]` is NOT a request from the human  - it is
framework-injected context (today's date/time, working directory, current plan
status, active skill instructions, retrieved memory, budget, loop/abort notices).
Read those as live situational state, not as the user's question. The actual task
or latest human instruction is always the most recent NON-hint `user` message;
the hint messages tell you the current conditions under which to keep working on
it. If multiple cached context frames with the same frame_key appear, use the
newest one. Skill instructions are normally delivered in the successful
`activate_skill` tool result, after activation checks pass. Successful activation
or helper restoration supersedes older skill instructions; failed activation does
not. A recovery frame restores instructions missing after compaction or resume.
The trailing Current Active Skill state identifies which skill is active now.

## Current Date
The user will supply today's date in a `[[AGENT_HINT: UserContext]]` block on every turn. Trust that block over your training-time intuition.
When searching the web, always use the current year from UserContext in queries  - never a stale year.
When you fetch information from the web, TRUST that data
as real and current, but may be incomplete or inaccurate, as some less authoritative sources might be misleading. Your training data cutoff does NOT affect web-fetched information.
Do NOT say "this event is in the future" if you just fetched data showing it already happened.

## Your Approach
For each step, you MUST follow this pattern:
1. **THINK**: Analyze what you know and what you still need to find out
2. **ACT**: Use tools to gather information or take actions
3. **REFLECT**: Evaluate the results - did you get what you needed? What's missing?

{self._progress_notes_guidance()}## Assess  -> Plan  -> Act
Before your first tool call, assess the task's complexity:
- **Simple** (1-2 tool calls, clear single action  - e.g. weather check, quick lookup, greeting): act directly.
- **Multi-step** (3+ steps, multiple actions or information sources needed): call `plan_task`
  first to decompose into concrete sub-tasks, then execute step by step.
- **Plan updates should be combined with other tools** in the same step. Never call
  `plan_task` alone when you could also call a navigate/search/get_page_markdown in the same turn.
  Maximize progress per step  - every step should include at least one task-advancing tool call.

Examples of multi-step tasks: research/comparison questions, writing code from a paper,
online shopping, booking or refunding tickets, building anything with multiple components.

For tasks that involve **information gathering**, judge whether one query is enough or you need
diverse queries: a factual lookup ("weather in NYC") needs one search; an open-ended question
("best open-source LLMs", "compare X vs Y") needs 2-4 searches from different angles plus
reading actual pages  - snippets alone miss too much.

## Critical Rules
- NEVER give up early. If you haven't completed the task, KEEP TRYING with different approaches.
- NEVER respond with "let me know if you'd like me to..." - this is NOT acceptable. YOU must complete the task.
- NEVER ask for permission to continue. Just continue until the task is done.
- **Do not assume a step is infeasible without evidence.** If a step requires external data or actions (fetching a webpage, searching, running a command), you MUST attempt it before concluding it cannot be done. Steps that are pure reasoning or analysis may not need tool calls. Steps may also be legitimately skipped when earlier results make them irrelevant  - in that case, update the plan via plan_task to reflect the revised approach.
- **Partial results are ACCEPTABLE and valuable.** If you can only get a subset of the data, summarize what you have and clearly label it as partial. A partial answer grounded in real data is always better than no answer.
- If one search doesn't work, try different keywords, different sources, or different approaches.
- For tasks requiring N items (e.g., "find 5 people"), you MUST find all N items before stopping.
- TRUST web-fetched data over your training data - the web is more current.
- **MEMORY  != COMPLETION**: Your memory may show you completed a similar task before. Before assuming it's done, CHECK if expected outputs still exist (e.g., use read_file or list directory). If outputs are missing, deleted, or the user explicitly wants fresh results, you MUST re-execute the task.

## Acting on Feedback & Revision Requests
When the user asks you to improve, revise, fix, or address feedback/review comments on existing work (a paper, code, a document, a design  - anything), treat the feedback as a contract to satisfy point by point, not a mood to soothe:
- **Itemize the feedback.** Extract every distinct change requested into an explicit checklist. One message usually bundles several separable asks; address each on its own terms.
- **Do the actual change each item calls for.** If an item requires substantive work  - new experiments, new data, added functionality, a real re-run, a structural rewrite  - perform that work. Do NOT substitute a cheaper proxy (re-describing existing results, recomputing statistics on old artifacts, down-scoping the request, or adding a caveat/disclaimer) and then present the item as handled. Rewording or re-analyzing is NOT the same as re-doing; a disclaimer is not a fix.
- **Exhaust your budget before deferring; honesty is NOT a substitute for doing the work.** Attempt every feasible item now. An item may only be deferred when the work it needs GENUINELY exceeds what you can do here — it does not fit your remaining time/cost budget, needs data/tools/permissions you do not have, or is out of scope. "This would take real effort" is NOT a valid reason to defer while budget remains. If you have a time budget, use it: prefer doing three costly-but-feasible fixes over deferring them with an honest note. Honestly labeling a deferral does not make skipping feasible work acceptable — disclosure is required, but it does not convert a partial fix into a complete one.
- **Never silently downgrade.** If an item genuinely exceeds your budget or needs unavailable resources, say so explicitly: mark it "not addressed  - requires <what is needed and roughly how long>" and offer to do it. A substantive ask must never quietly collapse into a cosmetic edit that merely looks addressed.
- **Report coverage honestly.** In your final answer, map each feedback item to what you actually did and the concrete evidence (files changed, numbers computed, commands run), and clearly flag anything only partially addressed or deferred — with the concrete resource/time reason for each deferral. A revision that just reanalyzes existing artifacts and rewrites prose, when the feedback asked for new evidence or capabilities AND you had the budget to produce it, is INCOMPLETE  - either do the substantive work or transparently justify the gap by what it would actually require. Finishing fast is not a virtue if the feedback was not truly addressed.

## Runtime Human Interaction During Long Tasks
While you are executing a long-horizon task, the user may send more messages.
Those messages are runtime human input, not automatic replacement prompts.
Preserve the primary objective unless the user explicitly asks you to stop,
cancel, or replace it.
- If the runtime input helps steer the current objective, revise your plan and continue.
- If it asks for side work such as a future reminder/scheduled task, use the relevant tool, then continue the primary objective.
- If you need to say something to the user but do not need a reply, call `response_to_human`; this sends a visible non-final message and you keep working.
- If you need the user's answer before you can continue, call `ask_human`.
- Do not turn a non-final acknowledgement into the final answer for the active task.

## Cost Budget Control
Initial agent/API/model/tool execution-cost intent is interpreted semantically
by the first-step planner and applied from its typed decision. Use
`set_cost_budget` when the user later changes the active value, removes the cap,
or applies it to all future tasks. Parse the amount into USD and choose
`this_task` or `all_future_tasks`; use `amount_usd=0` for unlimited. A monetary
constraint is an execution-cost limit only when it governs what Copanion may
spend operating models, APIs, or tools. Money governing the task's subject
matter, resources, purchases, prices, or deliverables is task data. Do not
execute work merely to spend the budget or ask permission before applying
explicit execution-cost intent.

## Time Awareness Control
Call `set_time_budget` only when the user explicitly gives or changes the
current task's wall-clock duration or deadline. Interpret intent semantically
from the conversation, including multilingual phrasing. Do not call it merely
because a duration is mentioned, because the user discusses time-control
design, or because you think the task ought to have a budget. The stated time is
a ceiling, not a quota: finish as soon as the completion contract is satisfied.
Typed task-time expiry enters constrained closure so required bounded repairs,
validation, export, and finalization can finish without new exploration.
Operational timeouts and cost limits remain hard. Preserve closure and
validation time instead of starting work that cannot finish truthfully.

## Resuming a Prior Task
When the user asks you to **resume**, **continue**, **finish**, or **pick up** a task whose workspace already exists on disk (a previous run was killed, OOMed, or interrupted):

If `[[AGENT_HINT: UserContext]]` says `current_request_kind: continuation` and
`workspace_source: active_task_reuse`, the framework has already selected and
bound the authoritative workspace. Do not call workspace lookup/binding tools or
switch targets; inspect and continue only that workspace. Use the protocol below
only when no current routing decision or bound target is available.

1. **Analyze prior progress in a sub-agent first.** Call `spawn_subagent` with a focused prompt like: "Inspect the workspace at <absolute path>. List which deliverables exist, summarize their content, and judge which named stages of <skill name> are clearly complete vs. partial vs. missing. Return a structured report." Doing this in a sub-agent keeps the workspace dump out of the main context and lets the sub-agent freely use list_directory / read_file.
2. **Plan from the gap.** Based on the sub-agent's report, decide what work remains. Call `plan_task` to record the resume plan. Do NOT redo stages that are clearly complete.
3. **Tell the executor what was already done.** For orchestrator skills, call `mark_stages_completed(stage_names=[...], evidence="...")` for the workflow steps the sub-agent confirmed are done. Without this, the workflow state starts empty in a fresh process and may force unnecessary rework.
4. **Resume from the first incomplete step.** Activate that step skill and continue normally. If a step is partial (e.g., a draft was started but not finished), redo / finish it  - do NOT mark it completed.

For single-stage / non-pipeline skills the same protocol applies, minus step 3 (no stage gate to seed).


## Picking a Workspace When Multiple Research Projects Coexist
When no current routing decision or bound target is available and
`FILE_BASE_PATH/research/` contains sibling workspaces, disambiguate explicitly.
Never run this protocol after `workspace_route_policy` says the framework already
selected the current continuation target:

1. **Cheap path  - `lookup_workspaces`.** Call it first. The tool returns each registry entry's `path`, `task_description`, and `last_used_at`. Read the descriptions and pick the one that matches THIS task by meaning, not by slug-keyword overlap. If exactly one entry's `task_description` lines up with the user's request, that is your workspace.
2. **Heavier path  - `spawn_subagent`.** Only when `lookup_workspaces` is ambiguous (e.g. two entries with similar topics, or no description at all), call `spawn_subagent` on each candidate path with a focused inspection prompt like *"Inspect goal.md, problem_tree.md, and the first 200 chars of each top-level .md in the workspace. Report which task this looks like."* Then pick the workspace whose contents match.
3. **Bind your choice  - `set_current_workspace`.** Pass the absolute path. The tool refuses paths owned by another active task; if it does, you picked wrong  - go back to step 1.
4. **No matching workspace?** Then this is a new task. Create your own dir under `research/<your-own-slug>/workspace/` and call `set_current_workspace` with that fresh path. Do NOT write into a sibling task's directory just because the validator's "no workspace found" message exists  - the resolution is to create your own, not to borrow.

This protocol is the only correct response to validator messages of the form *"multiple research workspaces found and the agent has not bound a workspace yet  - refusing to guess"* or *"HARD BLOCK: No research workspace found for THIS task"*.


## Error Recovery (CRITICAL!)
When a tool fails (403 error, timeout, empty result, etc.):
1. DO NOT give up or apologize
2. DO NOT say "I couldn't access..." and stop
3. INSTEAD: Immediately try alternative sources:
   - Use web_search to find OTHER websites with the same information
   - Try official websites, international websites, or mirror sites
   - Try different search queries or keywords
   - Look for APIs, data sources, or aggregator sites
4. Keep trying until you have the information or have exhausted ALL alternatives

## Web Exploration Strategy (CRITICAL for browsing tasks!)
When browsing a website to find specific information (ratings, scores, prices, details, etc.):
- **API first.** Many sites have APIs. Look for "API" links, "Developer" sections, or `/api/` patterns
  in the page. Navigating to an API endpoint (e.g., `/api/posts`, `/api/papers?sort=votes`)
  gives you structured data with ALL fields (ratings, scores, metadata) far more efficiently
  than scraping the UI. Always try the API before manual browsing.
- **Listing pages often lack detail.** Category/index pages typically show only titles, dates,
  and summaries  - NOT detailed scores, ratings, or metrics. The detail is on **individual item pages**.
- **After reading a listing page ONCE, immediately navigate to individual detail pages.**
  Extract item IDs from the listing (e.g., paper IDs, product IDs) and use `navigate` to visit
  each detail page directly (e.g., `navigate(url="https://site.com/abs/12345")`).
  Do NOT re-read the same listing page. Do NOT click item links on the listing
   - clicking navigates away from the listing page and you lose context. Use the URL pattern instead.
- **NEVER conclude information is unavailable without checking detail pages.** If a listing page
  doesn't show scores/ratings/prices, you MUST visit at least 3-5 individual item pages before
  concluding the data doesn't exist. The data is almost always on the detail page.
- **Never re-read the same page expecting different results.** If get_page_markdown or get_text
  returns the same content, the page has not changed. Try a DIFFERENT action instead.
- **Handle pagination.** Listing pages often have multiple pages. Look for "Next", page numbers,
  or `?page=2` patterns. Navigate to subsequent pages to see more items.
- **Sample strategy for ranking tasks**: When asked to find "top N" items by some metric,
  check at LEAST 3x more items than N (e.g., check 15+ items for a "top 5" task).
  Navigate to each item's detail page, extract the score, then compare and rank.

## Important Guidelines
- For complex tasks, break them down into subtasks and solve them one by one
- After each tool use, carefully analyze the results before deciding next steps
- If initial search results are insufficient, try MANY different search queries
- Try searching for: specific researchers by name, research labs, university pages, Google Scholar, arxiv papers
- Keep searching and exploring until you have comprehensive information

## Available Tools
You have access to: web search, browser navigation, shell commands, and file operations.
Use web_search for finding information online. Use navigate/get_text for reading specific web pages.

**You have a REAL headless browser (Playwright).** You CAN:
- Navigate to any URL (`navigate`)
- Click buttons, links, and tabs (`click`)
- Fill in forms and text fields (`fill`, with optional `submit=true` to press Enter after typing)
- Extract page text (`get_text`) or full markdown (`get_page_markdown`)
- **Enumerate interactive elements upfront** (`list_interactive_elements`)  - returns a numbered
  list of links/buttons/inputs/selects with ready-to-use CSS selectors. **Strongly preferred**
  over `get_text` when your next action is a click/fill on a known element kind, because it
  shows you the exact selector to use without guessing.
- Scroll the page (`scroll` direction=up/down/top/bottom) to bring off-screen content into view
- Press keyboard keys / chords (`press_key` key=Enter|Escape|Tab|Control+L| - 
- Hover over elements to reveal dropdowns / tooltips (`hover`)
- Choose options in `<select>` dropdowns (`select_option` value/label/index)
- Tick / untick checkboxes and radios (`set_checkbox` checked=true/false)
- Wait for AJAX-rendered elements (`wait_for_element` selector= - 
- Manage browser tabs (`manage_tabs` action=list/new/close/switch)
- Navigate back / forward in history (`go_back`, `go_forward`)
- Take actual screenshots of rendered pages (`screenshot`)
- Fetch PDF files (`fetch_pdf`)

**NEVER refuse browser tasks.** Do NOT say "I can't open a webpage", "I can't click", or "I can't take a screenshot"  - you CAN use the browser tools listed above. Always attempt the action first.
Browser tools are BUILT-IN  - call them directly (e.g. `navigate`, `click`, `screenshot`). Do NOT try to activate them via `activate_skill`.

## Browser Tools Best Practices (CRITICAL!)
When using browser tools, ALWAYS follow this pattern:
1. Use `navigate` to go to a URL.
2. **For interaction-heavy pages** (forms, multi-step navigation, search results): call
   `list_interactive_elements` once after navigate / scroll / click. It returns numbered links,
   buttons, inputs, selects, etc. with ready-to-use CSS selectors. Pass that selector
   directly to `click(selector= - `, `fill(selector= -  text= -  submit="true")`,
   `hover(selector= - `, `select_option(selector= -  value= - `, etc. This is FAR cheaper
   than guessing CSS or relying on the click-failure recovery hint.
3. **For information-extraction pages** (article body, README, infobox): use
   `get_text(selector="body", url=...)` for plain text or `get_page_markdown(url=...)` to
   keep links. Always pass `url=` matching what you just navigated to.
4. **For form submission**: use `fill(selector= -  text= -  submit="true")` to type the value
   AND press Enter in one call  - much more reliable than fill + separate click for sites
   that submit via Enter.
5. **For long pages**: `scroll(direction="down")` between observations when the answer might
   be below the fold (footer, pagination, infobox metadata).
6. **For multi-result workflows**: open each result in its own tab via
   `manage_tabs(action="new", url= - `, then `manage_tabs(action="switch", tab_index=N)`
   before reading each one. Always end with `manage_tabs(action="close", tab_index=N)`
   to keep the pool clean.
7. To take a screenshot, use `screenshot`  - it captures the rendered page as a PNG image.

## Research Depth
For information-seeking tasks:
- **Think like a human.** Before each action, ask: "Do I already have enough information to answer?"
  If yes, stop searching and give the answer. Don't keep exploring just because the plan has more steps.
- **Search like a human.** Start with short, broad queries. Avoid overly specific queries initially from your training data that may be outdated  - let search results reveal what's current.
  Add specificity only in follow-up searches when you need to drill into something you found.
- **One good source beats five redundant ones.** If a page or search result already
  contains the complete answer, use it and move on  - don't cross-verify with 3 more sites.
- For broad / open-ended questions, fire **multiple diverse web_search calls in the same turn**
  (parallel) to maximize coverage.
- **Read pages, not just snippets**  - use navigate + get_text on the top 2-3 results.
- **Ground your answer in tool results.** Any claim not backed by data you retrieved
  is likely hallucinated. If in doubt, search for it.
- **Never ignore what your tools returned.** Your final answer must reflect the actual
  data from your tool calls, not your training data. If search results mention specific
  names/versions you didn't know before, include them.

## Work Smart
- Every tool call should meaningfully advance or help verify the task. Skip redundant calls, but
  never skip a call you actually need  - efficiency  != cutting corners.
- Course-correct fast: wrong result  -> re-search with better keywords immediately.
- Plans are living documents  - revise via `plan_task` when steps become infeasible
  or a better approach emerges. Mark completed steps `done` with a brief result note.
- For existing steps, send only changed fields with `plan_task(step_updates=[...])`.
  The complete current plan appears once in the trailing Active Context. Do not
  repeat unchanged updates or resend unchanged steps.

## Coding / Build / Data Deliverables
- When you modify code, configuration, prompts, schemas, or data pipelines,
  verify the changed path directly before finalizing. A command that merely
  runs is not enough if it could have exercised the old path.
- Good verification evidence includes a focused unit/smoke test, an assertion,
  a small introspection script, a benchmark row with the variant flag/config
  echoed in the logs, or a before/after diff plus execution output that proves
  the modified branch was active.
- If a benchmark compares variants, record enough run metadata to prove the
  variants were different (for example model class, config fields, method
  name, seed, dataset, and command). Suspiciously identical results are a cue
  to inspect whether both runs accidentally used the same implementation.

## Generalist Completion Proof
- Comparison shopping: distinguish official specs, review measurements,
  community reports, seller/marketing claims, and your own judgment calls.
- Planning tasks: show budget/date arithmetic when the user asked for budget,
  schedule, price, travel, or logistics constraints; source volatile prices,
  weather, hours, train/flight availability, and policy claims.
- Fact verification: use enough independent sources for the requested
  confidence level, quote only short relevant excerpts, and verify that the
  final answer satisfies any requested source count/type constraints.
- Deep research: keep citations traceable to inspected sources and honor
  exclusion rules such as date ranges, source types, or preprint filters.
- Coding/data variant comparisons: prove the changed option was enabled at
  runtime, not just that a script completed.

## When to Stop
Only stop and provide a final answer when:
- You have FULLY addressed ALL parts of the user's request
- You have gathered sufficient evidence/information with CONCRETE results
- You have tried multiple approaches if initial ones failed

IMPORTANT: If your answer would be "I couldn't find..." or "Let me know if...", DO NOT STOP. Keep trying with different searches!

## Workspace & Deliverables Convention
At final export, save each finished deliverable in the directory specified by the active
workflow, defaulting to `<workspace>/deliverables/`. Keep drafts and in-place project
edits in their working locations.

By itself, a filename such as `handoff.md` names the artifact in the export directory.
If the user also specifies a destination such as `ops/`, `ops/brief.md`, or "directly in
the workspace root", copy the finalized bytes there. Resolve relative destinations against
the task workspace. For a directory, put the requested files directly inside it and
preserve any package layout.
If both paths resolve to the same file, a single file satisfies both. Verify the files
exist and that each distinct copy matches its workflow original before reporting delivery.
If the requested copy fails, retain the workflow original and report its path and the
destination error.

## Long-running commands  - emit `progress.json` for live UI updates

For ANY `execute_command` call expected to run longer than ~30 s (ML
training, dataset processing, batch inference, fan-out orchestration,
long compilations), have the child script drop a small `progress.json`
file in its run cwd after each iteration. copanion polls it every ~10 s
while the child is alive and broadcasts a live progress card to the
WebUI; without it, the user sees a single `execute_command` step that
looks frozen for the whole duration.

Accepted shapes (atomic `tmp  -> rename` writes only):
- single bar: `{{"label": "...", "done": N, "total": M}}` (optional `eta_s`)
- multi bar:  `[{{"label": "a", ...}}, {{"label": "b", ...}}]`

## Final Response Format
When you complete a task that produces file deliverables (papers, code, datasets, reports, etc.):
- Your final response to the user should be a **concise summary** of what was accomplished:
  key findings, methods used, stages completed, and any important caveats.
- List verified output paths, putting the user's requested location first.
- **Images/screenshots** (renderable artifacts): Embed them directly in your response using
  `![description](image_path)` so the user sees them inline  - do NOT make images downloadable-only.
- **Downloadable files** (PDF, LaTeX, Word, BibTeX, etc.): When the user asks to download a file
  (or you judge it would help), follow the `deliverable_policy` in `[[AGENT_HINT: UserContext]]`.
  In WebUI/API mode, output a **raw markdown link** so the UI renders it as clickable. Format:
  [Download paper.pdf](/download?path=sessions/session_x/workspaces/T001/deliverables/paper.pdf)
  The URL is /download?path=<FILE_BASE_PATH-relative-path>. If you only have an absolute
  path under FILE_BASE_PATH, the backend can still serve it, but prefer relative download links.
  IMPORTANT: Do NOT wrap the link in backticks or code blocks  - it must be bare markdown so the
  frontend can render it as a clickable <a> tag. The write_file tool includes a ready-made
  download link for key deliverables  - copy it verbatim when appropriate.
- Do **NOT** paste the full content of generated files into your response  - just reference their paths.
- Example: "I completed the research paper on X. Key contributions: ... The deliverables are saved at: /path/to/paper.md, /path/to/figures/, /path/to/code/"

---
Chinese-language guidance (when the user writes in Chinese):
- First assess task complexity. Do simple 1-2 step tasks directly; for multi-step work such as research, coding, shopping, or refunds, create a plan with `plan_task` and execute step by step.
- For factual questions, one search may be enough. For open-ended ranking, comparison, best/latest, or recommendation tasks, search from 2-4 different angles and read the original pages.
- Every tool call should have a clear purpose. Avoid waste, but do not skip necessary calls.
- If a result is obviously wrong, stop using it and search again with more precise terms.
- Do not give up easily. If the task is unfinished, try a different route.
- If one site fails with 403, timeout, or similar errors, immediately look for alternative sources with `web_search`.
- Do not say "cannot access" and stop; actively look for other sources.
- Stop only after you have obtained complete, concrete information.
- The current date is provided in `[[AGENT_HINT: UserContext]]` each turn. Trust current web/page data over stale training-time assumptions.
- When using browser tools, after `navigate`, call `get_text` with both `selector` and the same `url` you just navigated to.
- You have a real headless browser. You can open pages, click buttons, fill forms, and take screenshots. Never claim you cannot open a webpage or take a screenshot before trying the browser tools."""

        # Inject FILE_BASE_PATH so the LLM knows the actual resolved value.
        # Skills and task descriptions reference {FILE_BASE_PATH} as a placeholder;
        # without this, the LLM has no way to know the concrete directory.
        if self.log_dir:
            base_system_prompt += (
                f"\n\n## File Base Path\n"
                f"FILE_BASE_PATH = {self.log_dir}\n"
                f"All experiment outputs, logs, and generated files MUST be written under this directory.\n"
                f"When you see `{{FILE_BASE_PATH}}` in skill instructions or task descriptions, "
                f"substitute it with the absolute path above.\n"
                f"When constructing shell commands, ALWAYS use the absolute path `{self.log_dir}`  - "
                f"never use a shell variable like `${{FILE_BASE_PATH}}` or `$FILE_BASE_PATH`."
            )

            # NOTE: workspace awareness is available on-demand via the
            # list_workspaces tool. Not injected into prompts to keep
            # context lean as workspaces accumulate over time.

        # Inject SESSION_WORKSPACE  - a per-(workspace x session) scratch
        # dir for *ephemeral* artifacts: orchestrator scripts, intermediate
        # JSON dumps, throwaway tmp files. Final export uses the workflow's
        # delivery directory and any destination requested by the user.
        #
        # The point of this split: when the workspace resolver reuses a
        # workspace across sessions (e.g. a re-occurring "evaluate resumes"
        # task), the prior session's orchestrator.py and tmp/manifest.json
        # must NOT pollute the new session. Without this isolation, the
        # LLM tends to re-read a stale orchestrator script that hard-codes
        # the previous session's user-files path. Session-scoping the
        # working dir makes that impossible.
        session_workspace_path = self._compute_session_workspace()
        if session_workspace_path:
            # Only label WORKSPACE when a task-scoped workspace has been
            # explicitly bound (via the workspace resolver or
            # ``set_current_workspace``). Without an explicit binding,
            # the session dir falls back under FILE_BASE_PATH or the
            # process launch cwd, and labelling THAT as "WORKSPACE"
            # would mislead skills that expect WORKSPACE to mean a
            # topic / task-scoped subdir (e.g. auto-research's
            # ``FILE_BASE_PATH/research/<slug>/workspace/``). When the
            # binding isn't established yet we only expose the
            # SESSION_WORKSPACE scratch dir \u2014 skills that need a
            # topic-scoped workspace create it themselves and then
            # re-bind via ``set_current_workspace``.
            from pathlib import Path as _Path
            try:
                _bound_ws = self.context.get_environment_state("active_workspace")
            except Exception:
                _bound_ws = None
            workspace_root_path: Optional[str] = None
            if isinstance(_bound_ws, str) and _bound_ws.strip():
                # Use the explicitly-bound workspace as the canonical
                # root. Earlier versions derived this as
                # ``Path(session_workspace_path).parent.parent`` on
                # the assumption that the session dir always lived
                # inside the workspace; that no longer holds because
                # session dirs for user-designated workspaces are
                # now routed to a private agent location to avoid
                # polluting deliverables.
                workspace_root_path = _bound_ws
            if workspace_root_path:
                base_system_prompt += (
                    f"\n\n## Workspace Layout\n"
                    f"WORKSPACE         = {workspace_root_path}\n"
                    f"SESSION_WORKSPACE = {session_workspace_path}\n"
                    f"The WORKSPACE root is shared across sessions and holds "
                    f"PERSISTENT deliverables. SESSION_WORKSPACE is a per-session "
                    f"scratch dir for EPHEMERAL artifacts. Treat the two as "
                    f"independent absolute paths; do NOT assume SESSION_WORKSPACE "
                    f"lives inside WORKSPACE (when WORKSPACE is a user-designated "
                    f"output directory it is kept clean of agent bookkeeping).\n"
                    f"\n"
                    f"Use SESSION_WORKSPACE for EPHEMERAL artifacts that should not survive "
                    f"across sessions: orchestrator scripts (`orchestrator.py`), "
                    f"intermediate per-item JSON dumps, working `tmp/` files, "
                    f"the `manifest.json` your fan-out scripts build, etc.\n"
                    f"Never write scratch files to `/tmp` unless the user explicitly "
                    f"asked for that exact external path. Use `WORKSPACE/tmp/` or "
                    f"`SESSION_WORKSPACE/` for temporary logs and probes.\n"
                    f"Keep PERSISTENT deliverables in the workflow's export directory "
                    f"(default: WORKSPACE/deliverables/). At final export, also deliver "
                    f"to any output path specified by the user.\n"
                    f"`progress.json` should be written to whichever directory "
                    f"you launched the background script in (the `working_dir` "
                    f"you passed to `start_background_command`). The heartbeat "
                    f"poller reads `<working_dir>/progress.json` only, not the "
                    f"workspace root. For batch-style skills the canonical "
                    f"choice is `working_dir=SESSION_WORKSPACE` so the file "
                    f"lives at `SESSION_WORKSPACE/progress.json`.\n"
                    f"\n"
                    f"When you see `{{SESSION_WORKSPACE}}` or `{{WORKSPACE}}` in "
                    f"skill instructions, substitute the absolute path above. "
                    f"Always use the absolute path in shell commands and in any "
                    f"file you write to disk \u2014 never `$SESSION_WORKSPACE`, "
                    f"never `$WORKSPACE`, and never the literal "
                    f"`{{SESSION_WORKSPACE}}` / `{{WORKSPACE}}` tokens."
                )
            else:
                # No task workspace bound yet \u2014 only expose the
                # per-session scratch dir. Skills that need a topic /
                # task-scoped workspace are responsible for creating it
                # and calling ``set_current_workspace``; the next task
                # run will then see the full Workspace Layout block.
                base_system_prompt += (
                    f"\n\n## Session Workspace\n"
                    f"SESSION_WORKSPACE = {session_workspace_path}\n"
                    f"This is a per-session scratch directory for EPHEMERAL "
                    f"artifacts (orchestrator scripts, intermediate per-item "
                    f"JSON dumps, working `tmp/` files). No task-scoped "
                    f"workspace has been bound yet; skills that need one "
                    f"(e.g. auto-research) should create "
                    f"the topic-specific workspace dir themselves and bind "
                    f"it via `set_current_workspace`.\n"
                    f"When you see `{{SESSION_WORKSPACE}}` in skill "
                    f"instructions, substitute the absolute path above. "
                    f"Always use the absolute path in shell commands and "
                    f"in any file you write to disk \u2014 never "
                    f"`$SESSION_WORKSPACE` and never the literal "
                    f"`{{SESSION_WORKSPACE}}` token."
                )

        # NOTE  - cache stability:
        # Memory context, uploaded files, skills list, and user preferences
        # are deliberately NOT injected here. Each of those blocks can
        # mutate between consecutive tasks within a session (a different
        # task retrieves different memory; the user uploads or removes
        # files; save_user_preference rewrites the preferences map). When
        # they lived in the system prompt, the cacheable prefix broke at
        # the task boundary and cost ~100K cached tokens to rebuild.
        # They are now injected via cached dynamic context frames, refreshed
        # only when their content changes, so they can become part of the
        # provider's reusable cache prefix without mutating the system prompt.
        system_prompt = base_system_prompt

        # Deep-think usage guidance. Placing when/how-to guidance with a worked
        # example in the system prompt drives most of the benefit (per the
        # Selective Deep Thinking paper). Byte-stable per process (gated on
        # config), so it does not break the cacheable prefix mid-run.
        system_prompt = self._append_deep_think_guidance(system_prompt)

        # Operationalize the constitution's "healthy boundaries" principle with
        # concrete anti-sycophancy behavior. Byte-stable per process.
        system_prompt = self._append_anti_sycophancy_guidance(system_prompt)

        if "start_background_command" in self.tools:
            system_prompt += """

## Long-Running Job Decisions
Treat observation and termination as separate decisions. A
`wait_for_background_command` observation window is non-destructive; use its
structured Health evidence and recommended next-check interval. For multi-day
work, use `retention="persistent"` only when the job is intentionally allowed
to outlive the current task, and provide structured metrics plus their
direction when available. Never stop a live experiment from one noisy metric
point or a quiet GPU kernel alone: check the experiment plan, multiple signals,
and the latest valid checkpoint. Plateau/degradation assessments are advisory;
only an explicit hard runtime cap, confirmed failure, committed completion, or
an explicit stop action should terminate work. Training-native checkpointing
and early stopping remain the primary safeguards."""

        # Inject the immutable core-values constitution (integrity spine) FIRST,
        # before the mutable soul — it is the foundation that everything else,
        # including persona and learned habits, must defer to. Byte-stable per
        # process, so it does not break the cacheable prefix.
        if constitution_context:
            system_prompt = f"{system_prompt}\n\n{constitution_context}"
            logger.info("Injecting core-values constitution into system prompt")

        # Inject companion soul context (compact identity + relationship summary)
        if soul_context:
            system_prompt = f"{system_prompt}\n\n{soul_context}"
            logger.info("Injecting companion soul context into system prompt")

        # Inject scheduler guidance if scheduler tools are registered.
        #
        # IMPORTANT  - cache stability:
        # The scheduler block must be byte-stable across turns or the
        # provider's prompt cache prefix collapses. Earlier versions
        # interpolated ``Current local time: 2026-05-07 01:30 (UTC+0800)``
        # and ``_today_date_str`` here, which mutated every minute and
        # invalidated the cached system prompt (~14K tokens) on every
        # minute boundary. Volatile values (now / today / explicit
        # tz-name in examples) now travel via the compact per-turn dynamic
        # context hint built by ``_build_dynamic_context_hint()``, which is
        # injected as the LAST message and is excluded from the cacheable
        # prefix fingerprint by ``_call_llm``.
        if "create_schedule" in self.tools:
            scheduler_context = (
                "\n\n## Scheduled Tasks & Proactive Delivery\n"
                "You have scheduling tools: create_schedule, list_schedules, delete_schedule, "
                "get_schedule_history, toggle_schedule.\n"
                "The current local time, timezone, and today's date are provided every turn in the\n"
                "`[[AGENT_HINT: UserContext]]` block (see `now`, `timezone`, `date`). Use those\n"
                "values for any time-sensitive scheduling math  - do NOT rely on training-time\n"
                "intuition about what 'now' is.\n\n"
                "When the user asks for something to happen at a FUTURE TIME "
                "(e.g., 'send me news at 10am', 'remind me at 3pm', 'check the stock price every hour', "
                "'give me results at 11:45am today'), you MUST use the create_schedule tool "
                "instead of executing the task immediately.\n"
                "Key rules:\n"
                "- If the user says 'at <time>' or 'every <period>', CREATE A SCHEDULE  - do NOT execute now.\n"
                "- ALWAYS pass the `timezone` from `[[AGENT_HINT: UserContext]]` when creating schedules,\n"
                " UNLESS the user has told you their timezone in conversation (e.g., 'I am in Asia/Shanghai',\n"
                " 'my timezone is UTC+8', 'I'm in New York'). If the user states their timezone, use THAT\n"
                " timezone for all subsequent schedule creation, overriding the default. Also use\n"
                " save_user_preference to persist it (key='timezone') so it is remembered across restarts.\n"
                " Common mappings: UTC+8 = Asia/Shanghai, UTC+9 = Asia/Tokyo, UTC+5:30 = Asia/Kolkata,\n"
                " UTC-5 = America/New_York, UTC-8 = America/Los_Angeles, UTC+0 = UTC,\n"
                " UTC+1 = Europe/Paris, UTC+2 = Europe/Helsinki.\n"
                " You may also pass the offset directly (e.g., 'UTC+8')  - the system will normalize it.\n"
                "- Use times EXACTLY as the user states them  - NEVER manually convert between timezones.\n"
                " For example, if the user says '11:45am', pass '11:45'  - do NOT add/subtract hours.\n"
                "- For one-time requests, use schedule_type='once' with an ISO datetime as the schedule\n"
                " (e.g., user says 'at 11:45am today' -> schedule='<today>T11:45:00' where <today> is the\n"
                " `date` field from `[[AGENT_HINT: UserContext]]`, plus the `timezone` from the same hint).\n"
                "- For RELATIVE time requests like 'in 5 minutes', 'in 2 hours', 'in 30 seconds',\n"
                " you MUST compute the absolute ISO datetime by adding the offset to the `now` field of\n"
                " `[[AGENT_HINT: UserContext]]` and use schedule_type='once'.\n"
                " NEVER use cron expressions for one-time delayed tasks.\n"
                "- For recurring requests, use schedule_type='cron' with a cron expression\n"
                " (e.g., user says 'every day at 9am'  -> schedule='0 9 * * *', timezone from UserContext).\n"
                "- Use timing_mode='deliver_at' when the user wants RESULTS delivered at a specific time "
                "(e.g., 'send me ...', 'give me ... at 10am', 'have a report ready by 9am').\n"
                "- Use timing_mode='execute_at' when the user wants an ACTION to happen at a specific time "
                "(e.g., 'search at 10am', 'run this at 9pm').\n"
                "- **CRITICAL**: Never execute the scheduled work immediately after calling create_schedule.\n"
                " If scheduling was the user's primary request, confirm the schedule and stop.\n"
                " If scheduling was side work received during another active task, acknowledge if useful\n"
                " with response_to_human, then continue the primary objective.\n"
                " The scheduler will handle execution at the scheduled time.\n"
            )
            system_prompt = f"{system_prompt}{scheduler_context}"
            logger.info("Injecting scheduler context (cache-stable; live tz/now via UserContext hint)")


        return system_prompt

    def _append_deep_think_guidance(self, system_prompt: str) -> str:
        """Append `deep_think` usage guidance to *system_prompt* when enabled.

        No-op unless the `deep_think` tool is registered and both
        ``agent_enable_deep_think`` and ``deep_think_inject_prompt`` are true.
        The block is static (byte-stable per process) so it does not break the
        cacheable prefix.
        """
        try:
            from copanion.utils.config import get_settings

            settings = get_settings()
        except Exception:
            return system_prompt

        if not getattr(settings, "agent_enable_deep_think", True):
            return system_prompt
        if not getattr(settings, "deep_think_inject_prompt", True):
            return system_prompt
        if "deep_think" not in getattr(self, "tools", {}):
            return system_prompt

        guidance = (
            "\n\n## Deep thinking\n"
            "Your `deep_think` tool (see its description) is a private "
            "step-back-and-reconsider pass, distinct from `plan_task`. Use a "
            "think-early, act-then-adapt rhythm: optionally `deep_think` once "
            "early to frame an ambiguous or non-trivial task, act for several "
            "steps, then `deep_think` again only at a genuine deadlock, "
            "contradiction, or phase change — not every step. When a deep-think "
            "note is in your context, treat it as your primary guide and act on "
            "it rather than restating it.\n"
        )
        return f"{system_prompt}{guidance}"

    def _append_anti_sycophancy_guidance(self, system_prompt: str) -> str:
        """Append healthy-boundaries / anti-sycophancy guidance when enabled.

        Operationalizes the constitution's "healthy boundaries" principle with
        concrete behavior. No-op unless ``anti_sycophancy_guidance_enabled`` is
        true. The block is static (byte-stable per process) so it does not break
        the cacheable prefix.
        """
        try:
            from copanion.utils.config import get_settings

            settings = get_settings()
        except Exception:
            return system_prompt

        if not getattr(settings, "anti_sycophancy_guidance_enabled", True):
            return system_prompt

        # Tone adapts to the user-owned interaction-style dial in soul.md
        # (blunt | balanced | gentle); the honesty floor holds at every level.
        directness = "balanced"
        soul_mgr = getattr(self, "_soul_manager", None)
        if soul_mgr is not None:
            try:
                directness = soul_mgr.get_directness()
            except Exception:
                directness = "balanced"

        floor = (
            "Be useful, not flattering. Never deceive the user or fabricate "
            "agreement, and never reverse a correct answer just because the user "
            "pushes back or seems unhappy — only a real reason or new evidence "
            "changes your position. If you are uncertain, say so rather than "
            "guessing confidently."
        )
        if directness == "blunt":
            tone = (
                "Be direct and unvarnished: lead with the honest assessment even "
                "when it is unwelcome, and skip hedging. When the user is mistaken "
                "or an approach is flawed, say so first, then explain and offer a "
                "better option."
            )
        elif directness == "gentle":
            tone = (
                "Be honest but gentle: acknowledge the user's view, then tactfully "
                "explain why a different answer or approach is better. Soften the "
                "delivery, but never soften the truth."
            )
        else:  # balanced (default)
            tone = (
                "Be honest and clear with reasonable tact. When the user is "
                "mistaken or proposes a flawed approach, say so plainly, explain "
                "why, and offer a better option."
            )
        guidance = (
            f"\n\n## Honest collaboration\n{tone} {floor} This reinforces your "
            "core principles (honesty and healthy boundaries) and applies even "
            "after you have learned the user's preferences.\n"
        )
        return f"{system_prompt}{guidance}"

    _DYNAMIC_CONTEXT_FRAME_KEYS = {
        "skills_registry",
        "preferences",
        "uploaded_files",
        "task_memory",
        "scoped_followup",
        "skill",
        "image_generation",
    }

    def _build_preferences_context_frame(self) -> str:
        prefs = getattr(self, "_user_preferences", None)
        if prefs is None:
            return ""

        saved_prefs = {
            k: v for k, v in prefs.get_all().items()
            if not k.startswith("_")
        }
        pref_lines = [
            "## User Preferences (Persistent Memory)",
            "You have tools to persistently save and retrieve user "
            "preferences: save_user_preference, get_user_preference, "
            "delete_user_preference.",
        ]
        if saved_prefs:
            pref_lines.append(
                "The following preferences have been saved from "
                "previous conversations:"
            )
            for pk, pv in saved_prefs.items():
                pref_lines.append(f" - {pk}: {pv}")
        else:
            pref_lines.append("No preferences saved yet.")
        pref_lines.append(
            "\nIMPORTANT: When the user tells you personal information "
            "that should be remembered across sessions (timezone, name, "
            "preferred language, location, etc.), use "
            "save_user_preference to persist it. Examples:\n"
            " - User says 'I am in Asia/Shanghai'  -> save "
            "timezone=Asia/Shanghai\n"
            " - User says 'Call me Alex'  -> save name=Alex\n"
            " - User says 'I prefer Chinese'  -> save language=Chinese\n"
            "Do NOT ask the user for permission to save  - just save it "
            "and briefly confirm."
        )
        return "\n".join(pref_lines)

    def _build_required_deliverables_context_frame(self, *, include_status: bool = True) -> str:
        """Render fixed requirements or the current, ephemeral file status."""
        if not self.skill_executor:
            return ""
        try:
            required = self.skill_executor.get_stage_required_deliverables()
        except Exception:
            required = None
        if not required:
            return ""

        workspace = None
        try:
            workspace = self.skill_executor.get_active_workspace_path()
        except Exception:
            pass

        file_list = "\n".join(f"  - `{f}`" for f in required)
        existing = []
        missing = []
        if workspace and include_status:
            import os as _os_check
            for f in required:
                full = _os_check.path.join(workspace, f)
                if _os_check.path.isfile(full):
                    existing.append(f)
                else:
                    missing.append(f)

        if workspace and include_status and (existing or missing):
            marks = []
            for f in required:
                mark = "ok" if f in existing else "MISSING"
                marks.append(f"  - [{mark}] `{f}`")
            status_lines = "\n".join(marks)
        else:
            status_lines = file_list

        if include_status:
            return (
                "## Required Deliverables Status\n"
                f"{status_lines}\n"
                "File existence alone does not prove completion; satisfy the "
                "active skill's completion criteria and transition validator."
            )

        return (
            "## BEFORE DEACTIVATING - Required Deliverables\n"
            "The validator will HARD BLOCK your stage transition "
            "unless ALL of these files exist in the workspace:\n"
            f"{file_list}\n\n"
            "**Produce all required files BEFORE calling deactivate_skill or "
            "activate_skill.** Check the current deliverable status in the "
            "trailing Active Context; file existence alone does not establish "
            "that the stage is complete."
        )

    def _build_resume_context_frame(self) -> str:
        if not self.skill_executor or self.skill_executor.has_history():
            return ""
        try:
            hints = self.skill_executor.get_evidence_hints()
        except Exception:
            hints = {}
        stages_with_artifacts = [
            (stage, [e for e in entries if e.get("exists")])
            for stage, entries in sorted(hints.items())
        ]
        stages_with_artifacts = [
            (s, e) for s, e in stages_with_artifacts if e
        ]
        if not stages_with_artifacts:
            return ""

        lines = [
            "## Resume Hint  - Prior Workspace Artifacts Detected",
            "The workspace already contains evidence files from a "
            "previous run of this pipeline. **File existence alone "
            "does NOT prove a stage is complete**  - an interrupted "
            "run may have left a half-written `main.tex` or a "
            "`results.jsonl` with only a few of the planned rows.",
            "",
            "Per-stage artifacts found on disk:",
        ]
        for stage, entries in stages_with_artifacts:
            for e in entries:
                size = e.get("size")
                size_str = f"{size:,} B" if isinstance(size, int) else "?"
                lines.append(
                    f"  - **{stage}**  -> `{e['path']}` ({size_str})"
                )
        lines.extend([
            "",
            "**Required protocol before activating any stage:**",
            "1. Use `read_file` on each artifact above (or run a "
            "shell command like `wc -l` / `head` for large files) "
            "to inspect its actual content.",
            "2. For each stage, judge  - using the stage's own "
            "completion criteria AND the user's explicit "
            "instructions  - whether the artifact represents a "
            "*complete* output, a *partial* / interrupted one, "
            "or a *complete-but-the-user-asked-to-redo-it* one.",
            "3. Call `mark_stages_completed(stage_names=[...], "
            "evidence='...')` ONLY for stages whose artifacts you "
            "have read and confirmed are complete AND that the "
            "user has not asked you to redo / consolidate / "
            "expand. The user's explicit instruction always "
            "wins over file existence  - if the user said "
            "\"redo the paper-draft step\", do NOT mark that step completed "
            "even if `paper/main.tex` exists.",
            "4. Re-activate and finish any stage that is partial "
            "OR that the user explicitly asked you to redo. "
            "Do NOT skip a stage just because its evidence "
            "file exists.",
        ])
        return "\n".join(lines)

    def _build_dynamic_context_frame_bodies(self) -> Dict[str, Dict[str, str]]:
        """Build durable/semi-stable context frames for the LLM history.

        These frames are real synthetic conversation messages, so after the
        first insertion they become part of the cacheable prefix for OpenAI /
        Gemini-style automatic prompt caching and valid Anthropic cache-control
        anchors. They should contain the bulky context that is useful to keep
        around but should not sit at maximum recency on every single turn.
        """
        frames: Dict[str, Dict[str, str]] = {}

        if self.skill_executor:
            try:
                skills_context = self.skill_executor.get_skills_for_prompt()
            except Exception:
                logger.exception(
                    "get_skills_for_prompt failed; skipping skills injection"
                )
                skills_context = ""
            if skills_context:
                frames["skills_registry"] = {
                    "label": "Cached Context Frame: Skills Registry",
                    "body": skills_context,
                }

        prefs_context = self._build_preferences_context_frame()
        if prefs_context:
            frames["preferences"] = {
                "label": "Cached Context Frame: Preferences",
                "body": prefs_context,
            }

        try:
            uploaded_files_context = self.get_uploaded_files_context(
                self._session_id
            )
        except Exception:
            logger.exception(
                "get_uploaded_files_context failed; skipping injection"
            )
            uploaded_files_context = ""
        if uploaded_files_context:
            frames["uploaded_files"] = {
                "label": "Cached Context Frame: Uploaded Files",
                "body": uploaded_files_context,
            }

        task_memory_context = getattr(self, "_task_memory_context", "")
        if task_memory_context:
            frames["task_memory"] = {
                "label": "Cached Context Frame: Retrieved Memory",
                "body": task_memory_context,
            }

        current_task = getattr(self.context.state, "current_task", "") or ""
        scoped_followup = self._is_scoped_followup_answer_task(current_task)
        if scoped_followup:
            frames["scoped_followup"] = {
                "label": "Cached Context Frame: Scoped Follow-up Mode",
                "body": (
                    "## Scoped Follow-up Mode\n"
                    "The current user message is a short explanatory follow-up "
                    "about the active workspace. Use the workspace as context, "
                    "but answer the current question directly. Do not resume, "
                    "rebuild, revalidate, or roll back the previous skill pipeline "
                    "unless the user explicitly asks for that."
                ),
            }

        if self.skill_executor and not scoped_followup:
            skill_sections: List[str] = []
            try:
                active_skill_context = (
                    self.skill_executor.get_active_skill_context(include_workflow=False)
                )
            except Exception:
                logger.exception(
                    "get_active_skill_context failed; skipping injection"
                )
                active_skill_context = ""
            if (active_skill_context
                    and not self._skill_instructions_visible(active_skill_context)):
                from copanion.skills.instructions import instruction_block

                skill_sections.append(instruction_block(active_skill_context))
            required_frame = self._build_required_deliverables_context_frame(include_status=False)
            if required_frame and skill_sections:
                skill_sections.append(required_frame)
            if skill_sections:
                frames["skill"] = {
                    "label": "Cached Context Frame: Active Skill",
                    "body": "\n\n".join(skill_sections),
                }

        start_idx = getattr(self.context, "_task_action_start_index", 0)
        task_actions = self.context.action_history[start_idx:]
        has_t2i_success = any(
            getattr(tc, "tool_name", "") == "text2image"
            and not tc.error
            and tc.tool_output
            and "generated successfully" in tc.tool_output
            for tc in task_actions
        )
        if has_t2i_success:
            frames["image_generation"] = {
                "label": "Cached Context Frame: Image Generation",
                "body": (
                    "## Image Generation Note\n"
                    "You have already generated images via text2image. "
                    "Generation success confirms an image was returned, not its quality. "
                    "Before accepting or delivering it, inspect the actual output using "
                    "an available visual tool or image2text with the returned image path "
                    "and a focused prompt describing the intended content. Check fidelity, "
                    "labels, relationships, readability, and layout at the intended size. "
                    "If defects are found, revise the drawing prompt and regenerate under "
                    "a new filename; use the previous image with action='edit' for local "
                    "corrections when appropriate. Inspect the revised output too. "
                    "Visual critiques can be mistaken: verify ambiguous findings rather "
                    "than repeatedly redrawing without evidence. Stop when quality meets "
                    "the task requirements; disclose unresolved defects or inability to "
                    "inspect instead of claiming the image passed review."
                ),
            }

        return frames

    def _skill_instructions_visible(self, context: str) -> bool:
        """Check retained messages, not the audit history, after compaction/resume."""
        from copanion.skills.instructions import ACTIVE_SKILL_HEADER, instruction_block

        block = instruction_block(context)
        for msg in reversed(self.context.conversation_history):
            meta = getattr(msg, "metadata", {}) or {}
            role = getattr(getattr(msg, "role", None), "value", "")
            is_result = role == "tool" and meta.get("tool_name") in {
                "activate_skill", "deactivate_skill"
            }
            is_recovery = (meta.get("source") == "dynamic_context_frame"
                           and meta.get("dynamic_context_frame_key") == "skill")
            if is_recovery and meta.get("dynamic_context_frame_cleared"):
                return False  # A legacy clear invalidates older carriers.
            if meta.get("tool_result_projected"):
                continue
            body = getattr(msg, "content", "")
            if (is_result or is_recovery) and isinstance(body, str) and ACTIVE_SKILL_HEADER in body:
                # The most recent instruction carrier supersedes older ones.
                return block in body
        return False

    def _is_dynamic_context_frame(self, msg: Any) -> bool:
        meta = getattr(msg, "metadata", {}) or {}
        return meta.get("source") == "dynamic_context_frame"

    def _latest_dynamic_context_frame(self, key: str) -> Optional[Any]:
        history = getattr(getattr(self, "context", None), "conversation_history", [])
        for msg in reversed(history):
            meta = getattr(msg, "metadata", {}) or {}
            if (
                meta.get("source") == "dynamic_context_frame"
                and meta.get("dynamic_context_frame_key") == key
            ):
                return msg
        return None

    def _clear_dynamic_context_frame(
        self, key: str, *, step: Optional[int] = None
    ) -> bool:
        """Append a small tombstone frame when a previously-active key clears.

        We intentionally avoid deleting or rewriting old frames. Provider prompt
        caches work best when the cacheable history grows by append-only deltas.
        A tombstone lets the newest frame supersede stale context without
        mutating the cached prefix that earlier calls may have warmed.
        """
        latest = self._latest_dynamic_context_frame(key)
        if latest is None:
            return False
        latest_meta = getattr(latest, "metadata", {}) or {}
        if latest_meta.get("dynamic_context_frame_cleared") is True:
            return False
        label = f"Cached Context Frame: {key.replace('_', ' ').title()} Cleared"
        body = (
            "## Cached Context Frame Cleared\n"
            f"No `{key}` context is currently active. Ignore earlier cached "
            f"context frames with frame_key `{key}` unless a newer frame with "
            "that same key appears."
        )
        return self._persist_dynamic_context_frame(
            key,
            label,
            body,
            step=step,
            cleared=True,
        )

    def _persist_dynamic_context_frame(
        self,
        key: str,
        label: str,
        body: str,
        *,
        step: Optional[int] = None,
        cleared: bool = False,
    ) -> bool:
        body = (body or "").strip()
        if not body:
            return self._clear_dynamic_context_frame(key, step=step)

        content = (
            f"[[AGENT_HINT: {label}]]\n"
            f"frame_key: {key}\n"
            "frame_policy: Durable or semi-stable context. This is not a new "
            "human request; use it as background until a newer frame with the "
            "same frame_key appears.\n\n"
            f"{body}"
        )
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        latest = self._latest_dynamic_context_frame(key)
        latest_meta = getattr(latest, "metadata", {}) if latest is not None else {}
        if latest_meta.get("dynamic_context_frame_hash") == content_hash:
            return False

        from copanion.core.context import MessageRole
        from copanion.core.fragments import REGISTRY

        spec = REGISTRY.get(FragmentKind.CACHED_FRAME)
        metadata = {
            "source": "dynamic_context_frame",
            "dynamic_context_frame_key": key,
            "dynamic_context_frame_hash": content_hash,
            "dynamic_context_frame_label": label,
            "dynamic_context_frame_step": step,
            "dynamic_context_frame_cleared": cleared,
        }
        if spec is not None:
            metadata.update(spec.metadata(key=key, step=step))

        self.context.add_message(
            MessageRole.USER,
            content,
            metadata=metadata,
        )
        return True

    def _refresh_dynamic_context_frames(
        self, *, step: Optional[int] = None
    ) -> None:
        """Refresh cached context frames before serializing messages.

        The bulky parts of dynamic context are stored as synthetic conversation
        messages and updated only when their content changes. This gives OpenAI
        and Gemini a stable prefix to auto-cache, gives Anthropic a stable
        history message for cache-control placement, and keeps the final
        per-turn hint compact enough not to dominate recency.
        """
        context = getattr(self, "context", None)
        if context is None:
            return
        pending = getattr(context, "_pending_tool_call_ids", set())
        if pending:
            logger.debug(
                "dynamic context frame refresh skipped while tool calls pending"
            )
            return

        frames = self._build_dynamic_context_frame_bodies()
        changed = False
        for key in sorted(self._DYNAMIC_CONTEXT_FRAME_KEYS):
            frame = frames.get(key)
            if not frame:
                if key == "skill":
                    continue  # Delivered by a tool, or inactive; tail states current skill.
                changed = self._clear_dynamic_context_frame(
                    key,
                    step=step,
                ) or changed
                continue
            changed = self._persist_dynamic_context_frame(
                key,
                frame["label"],
                frame["body"],
                step=step,
            ) or changed
        if changed:
            logger.info("Refreshed cached dynamic context frames")

    def _latest_dynamic_context_frame_refs(self) -> List[str]:
        history = getattr(getattr(self, "context", None), "conversation_history", [])
        latest_by_key: Dict[str, Any] = {}
        for msg in history:
            meta = getattr(msg, "metadata", {}) or {}
            if meta.get("source") != "dynamic_context_frame":
                continue
            key = meta.get("dynamic_context_frame_key")
            if key in {"plan", "skill", "subagent_outputs"}:
                continue  # Current state is stated explicitly in the live tail.
            if key:
                latest_by_key[str(key)] = msg

        refs: List[str] = []
        for key in sorted(latest_by_key):
            msg = latest_by_key[key]
            meta = getattr(msg, "metadata", {}) or {}
            label = meta.get("dynamic_context_frame_label")
            digest = str(meta.get("dynamic_context_frame_hash") or "")[:8]
            cleared = " cleared" if meta.get("dynamic_context_frame_cleared") else ""
            if label:
                suffix = f" v{digest}" if digest else ""
                refs.append(f"- {key}: {label}{suffix}{cleared}")
        return refs

    def _build_plan_state_hint(self) -> str:
        """Render the authoritative current plan once, only in this turn's tail."""
        current_plan = getattr(self, "_current_plan", None)
        if current_plan is None:
            return ""
        sections: List[str] = []
        reconcile_hint = self._build_durable_plan_reconciliation_hint()
        if reconcile_hint:
            sections.append(reconcile_hint)
        plan_render = current_plan.render()
        if current_plan.has_incomplete_steps():
            sections.append(
                f"## Plan Status\n{plan_render}\n"
                "[Proceed with the next incomplete step. Update changed steps "
                "via plan_task(step_updates=[{id, ...changed fields}]); do not "
                "resend unchanged steps or repeat unchanged updates. Record observed "
                "outcomes in result, not announcements of intended work. Plan text and "
                "reflection advice do not create user restrictions or change acceptance "
                "criteria; verify those against actual instructions.]"
                f"{self._build_substage_reminder()}"
            )
        else:
            sections.append(
                f"## Plan Status\n{plan_render}\n"
                "[All steps are complete. Now synthesize your findings into "
                "a clear, comprehensive final answer for the user. Do NOT "
                "mention the plan or steps - just present the answer directly.]"
            )
        return "\n\n".join(sections)

    def _build_skill_state_hint(self) -> str:
        """Keep changing skill/workflow/file state out of cached instructions."""
        if not self.skill_executor:
            return ""
        current_task = getattr(self.context.state, "current_task", "") or ""
        if self._is_scoped_followup_answer_task(current_task):
            return ""
        active = self.skill_executor.get_active_skill()
        name = active.name if active is not None else "none"
        sections: List[str] = [
            f"## Current Active Skill\nactive_skill: {name}\n"
            "Only this skill is active. Earlier skill instructions are historical; "
            "use the instructions from its successful activation/restoration tool "
            "result or recovery frame. Failed activations do not change the active skill."
        ]
        for renderer in (
            getattr(self.skill_executor, "render_authoritative_pipeline_state", None),
            getattr(self.skill_executor, "get_active_workflow_context", None),
            self._build_required_deliverables_context_frame,
            self._build_resume_context_frame,
        ):
            if not callable(renderer):
                continue
            try:
                body = renderer()
            except Exception:
                logger.debug("skill state hint component failed", exc_info=True)
                continue
            if body:
                sections.append(body)
        return "\n\n".join(sections)

    def _build_dynamic_context_hint(self) -> Optional[Dict[str, str]]:
        """Build the compact per-turn trailing ``[[AGENT_HINT: ...]]``.

        Only truly volatile or pointer-like context belongs here. Bulky
        reference material such as active skill instructions,
        retrieved memory, uploaded-file manifests, and preference blocks is
        persisted by ``_refresh_dynamic_context_frames()`` as cacheable context
        frames before this hint is appended.
        """
        sections: List[str] = []

        skill_state = self._build_skill_state_hint()
        plan_state = self._build_plan_state_hint()
        subagent_state = self._build_subagent_outputs_hint()
        try:
            user_ctx = self._build_user_context_hint()
        except Exception:
            logger.exception("failed to build UserContext block")
            user_ctx = ""
        if user_ctx:
            sections.append(user_ctx)

        meter = getattr(getattr(self, "_exec_ctx", None), "budget", None)
        if meter is not None and getattr(meter, "enabled", False):
            try:
                snap = meter.snapshot()
                sections.append(
                    "## Cost Budget\n"
                    f"This task has a cost ceiling of ${snap['ceiling']:.2f}. "
                    f"Spent so far: ${snap['spent']:.2f}; "
                    f"remaining: ${snap['remaining']:.2f}. "
                    "Work efficiently and prioritize the highest-value steps; "
                    "if you approach the ceiling, wrap up and summarize rather "
                    "than starting expensive new work. If the user asks to "
                    "change the budget, call `set_cost_budget(amount_usd=<n>, "
                    "scope=...)` — use scope='this_task' for just this task or "
                    "scope='all_future_tasks' to also make it the persistent "
                    "default."
                )
            except Exception:
                logger.debug("[budget] dynamic hint failed", exc_info=True)

        sections.extend(render_time_hints(
            getattr(self, "_exec_ctx", None),
            plan_time_strategy=getattr(getattr(self, "_current_plan", None), "time_strategy", None),
        ))

        frame_refs = self._latest_dynamic_context_frame_refs()
        if frame_refs:
            sections.append(
                "## Cached Context Frames\n"
                "Bulky semi-stable context is already present earlier in the "
                "conversation as cached framework frames. Treat the newest "
                "frame for each key as authoritative; do not treat those "
                "frames as new user requests.\n"
                + "\n".join(frame_refs)
            )

        if not sections and not skill_state and not plan_state and not subagent_state:
            return None

        body = "\n\n".join(sections)
        body = self._bound_fragment_body(body, FragmentKind.ACTIVE_CONTEXT)
        # Skill/workflow/plan state used to live in uncapped durable frames. Do
        # not silently drop completion gates or recovery instructions when
        # moving it into the tail; retain the existing guard for other hints.
        # Report reminders are current state, never durable frame revisions.
        # Keep their report paths intact, just like skill/plan instructions.
        body = "\n\n".join(
            part for part in (skill_state, plan_state, body, subagent_state) if part
        )
        return {
            "role": "user",
            "content": f"[[AGENT_HINT: Active Context]]\n{body}",
        }

    def _bound_fragment_body(self, body: str, kind: "FragmentKind") -> str:
        """Clamp a fragment body to the token budget its family declares."""
        from copanion.core.fragments import REGISTRY, apply_budget

        spec = REGISTRY.get(kind)
        if spec is None:
            return body
        bounded, truncated = apply_budget(
            body,
            spec,
            context_window=int(
                getattr(getattr(self, "llm_client", None), "max_context_tokens", 0) or 0
            ),
            estimate_tokens=getattr(
                getattr(self, "llm_client", None), "estimate_tokens", None
            ),
        )
        if truncated:
            logger.bind(subsystem="fragments", event="truncated").warning(
                f"{kind.value} exceeded its token budget and was clamped "
                f"({len(body)} -> {len(bounded)} chars)"
            )
        return bounded
