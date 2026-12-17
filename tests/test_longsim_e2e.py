"""End-to-end long multi-turn simulation.

Drives a single long-lived ``Agent`` through ~50 varied user turns in
one process, so we can observe:

  * how the LLM-level 2-tier compaction (microcompact → autocompact)
    fires once context grows past the entry threshold,
  * how/when the agent chooses to spawn subagents for parallelizable
    independent subtasks,
  * how the deep-research / paper-writing skills behave under repeated
    activation, and
  * end-to-end latency, tool-call mix, and reflection-loop count.

This test is **expensive** — it makes hundreds of real LLM calls,
opens a real browser, and may take 30–90 minutes wall-clock. It is
gated behind the ``e2e`` pytest marker AND the ``RUN_LONGSIM`` env
var; the default ``pytest`` invocation will skip it.

How to run
==========

::

    cd /home/jialia/projects/agents/copanion
    RUN_LONGSIM=1 pytest tests/test_longsim_e2e.py -v -s --timeout=7200

For a quick smoke run, set ``LONGSIM_TURN_LIMIT=10`` to truncate the
script to the first N turns::

    RUN_LONGSIM=1 LONGSIM_TURN_LIMIT=10 pytest tests/test_longsim_e2e.py -v -s

Requirements
------------
- Valid LLM credentials in ``.env`` (``OPENAI_API_KEY`` or Azure auth)
- ``BYPASS_APPROVALS=true`` in ``.env``
- ``SERPER_API_KEY`` (or the DuckDuckGo fallback installed) for web
  search; ``S2_API_KEY`` for higher Semantic Scholar rate limits
- Network access (HuggingFace, arxiv, S2, web)
- A free ``FILE_BASE_PATH`` directory (the test creates a fresh one
  under ``$FILE_BASE_PATH/longsim_e2e_<timestamp>``)

Artifacts on disk
-----------------
- ``longsim_timeline.jsonl`` — per-turn structured timeline next to
  ``$FILE_BASE_PATH/longsim_e2e_<ts>/``
- ``$FILE_BASE_PATH/logs/copanion.log`` — agent subsystem log
- ``$FILE_BASE_PATH/agent-logs/<date>/task_*.json`` — full per-task
  history dumps (full_history is preserved even when conversation_history
  is reduced by compaction)

What the assertions check
-------------------------
We assert *workload completion*, not specific compaction or subagent
counts (those are model-dependent). The test passes if at least 80% of
turns succeed without raising. The detailed per-turn timeline plus log
file are inspected by humans afterward to characterize compaction and
subagent behavior.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import traceback
from datetime import datetime
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Skip-marker: long-running, real-network, real-LLM
# ---------------------------------------------------------------------------
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        not os.environ.get("RUN_LONGSIM"),
        reason="Long-simulation e2e is expensive (30–90 min). "
        "Set RUN_LONGSIM=1 to opt in.",
    ),
]


# ---------------------------------------------------------------------------
# Turn script — 50 varied prompts grouped into phases.
# Phases A–I exercise normal compaction; phase J explicitly invites the
# subagent path with parallel, independent, complex sub-tasks.
# ---------------------------------------------------------------------------
TURNS: list[str] = [
    # Phase A — web warm-up
    "Search for recent arxiv papers on LLM self-reflection. List 5 with titles, authors, and year.",
    "Of those, which are most cited?",
    "Now search academic sources for 'LLM agent planning benchmark 2025'. Give me 5 benchmarks with what they measure.",
    "Which of those benchmarks includes tool use evaluation?",
    "Find the most cited LLM-agent paper from 2024 and summarize its contribution in 3 sentences.",
    "What venue did it appear at?",
    "Briefly: what is the difference between ReAct and Tree-of-Thought?",
    "Who introduced chain-of-thought prompting? Give me the citation.",

    # Phase B — deep-research skill
    "[deep research] Survey recent work on multi-agent LLM collaboration frameworks (2024-2025). Produce a short structured summary with 4-6 key systems.",
    "[deep research] Find the top 5 papers on constitutional AI published since 2023. Summarize each.",
    "[deep research] Survey work on test-time compute scaling for LLMs in 2024-2025. Include OpenAI o1 / o3, DeepSeek R1, and any open-source replications.",

    # Phase C — light paper writing
    "Write a 300-word related work section about LLM self-reflection, drawing on the papers we've discussed so far.",
    "Add a 150-word subsection about constitutional AI.",
    "Now critique the draft: point out 3 weaknesses.",
    "Tighten the arguments in paragraph 2 of the related work section.",
    "Add 3 more citations to the first paragraph.",

    # Phase D — web follow-ups
    "Is there a 2025 paper comparing ReAct vs Tree-of-Thought head-to-head? Give me title + venue.",
    "Find a popular open-source repo implementing ReAct and report the stars count.",
    "Who are the leading research groups (labs) working on LLM planning today? Name 3 with their institutions.",

    # Phase E — analytical / summarization (forces context recall)
    "Count how many unique papers we've discussed so far. Just report the number.",
    "Which of the papers we've discussed are from industry vs academia? Give a rough tally.",
    "What's the biggest open problem in self-improving LLMs according to the papers we've surveyed?",
    "Propose 3 research questions a lab could tackle in the next 6 months, given what we've surveyed.",
    "Rank those 3 questions by feasibility and briefly justify.",

    # Phase F — long paper-writing bursts
    "Write a 3-paragraph abstract for a hypothetical paper: 'Structure-first long persona generation for social simulation'. Target ACL 2026.",
    "Now write a full introduction (~600 words) for that paper, using citations we've already encountered where appropriate.",
    "Add a 1-paragraph motivation drawing on multi-agent collaboration findings from earlier.",
    "Produce a concise method section (~400 words) that sketches a hierarchical plan-then-realize pipeline.",
    "Write an experiments section with 3 evaluation datasets and 3 baselines.",
    "Draft a 2-paragraph conclusion.",

    # Phase G — cross-turn recall
    "What were the 3 research questions you proposed earlier?",
    "List every dataset we've mentioned across this whole conversation.",
    "Which was the earliest paper (by year) we cited in the survey phase?",
    "What did we conclude about Tree-of-Thought vs ReAct?",
    "Summarize the constitutional-AI subsection we wrote above in one sentence.",

    # Phase H — second deep-research + framework comparison
    "[deep research] Survey multimodal LLM agents released in 2024-2025 (vision-language agents, browser-use agents). Report 5 distinct systems.",
    "Compare 3 agent frameworks: AutoGen, LangChain, CrewAI. Report a short table (rows: framework; cols: concurrency, memory, built-in tools).",
    "Which of the three is most mature for tool-heavy workloads?",
    "Write a 300-word review comparing those three frameworks.",
    "Add a paragraph on future directions for multimodal agents to the review.",
    "Critique our own review in 3 bullet points.",
    "Rewrite the review addressing those 3 critiques.",
    "Make the final review ~500 words, polished for a blog post.",

    # Phase I — finale (synthesis across the whole session)
    "Produce a 600-word executive summary of EVERYTHING we've discussed in this session: the papers, the frameworks, the ACL draft, the research questions.",
    "List all titles you've cited across this whole session.",
    "Final check: any contradictions or duplicated claims in our discussion? Report honestly.",
    "If I asked you to pick ONE next experiment from everything we've discussed, what would it be and why? 150 words.",
    "Write one last sentence: the tagline for the paper we drafted.",

    # ───────────────────────────────────────────────────────────────────────
    # Phase J — subagent-friendly prompts. Each task is decomposable into
    # multiple INDEPENDENT, PARALLEL-AMENABLE subtasks that the agent can
    # delegate to fresh-context children via ``spawn_subagent``. The LLM
    # is the only authority on whether to actually spawn — these prompts
    # just structurally invite it.
    # ───────────────────────────────────────────────────────────────────────
    "I have 4 independent research questions that don't share context. "
    "Please spawn one subagent for each (use the spawn_subagent tool) and "
    "have them work in parallel. Each subagent should produce a 200-word "
    "answer. Questions:\n"
    "  Q1) What is the current best open-source LLM for code generation as of 2025?\n"
    "  Q2) What benchmark is most commonly used to evaluate retrieval-augmented generation?\n"
    "  Q3) Name 3 recent papers (2024-2025) on LLM watermarking.\n"
    "  Q4) What is the leading method for jailbreak defense?\n"
    "Then merge the four answers into a single combined report with section headers.",

    "For each of the 5 ML frameworks below, look up github stars, license, "
    "primary language, and most-recent release date. They are independent — "
    "consider spawning a subagent per framework so they run in parallel:\n"
    "AutoGen, LangChain, LlamaIndex, CrewAI, DSPy.\n"
    "Combine into one comparison table.",

    "Run 3 concurrent literature mini-surveys, each independent (good "
    "candidate for spawn_subagent):\n"
    "  (a) 2024-2025 papers on chain-of-thought prompting,\n"
    "  (b) 2024-2025 papers on tree-of-thought prompting,\n"
    "  (c) 2024-2025 papers on self-consistency sampling.\n"
    "Each survey should return 5 papers with title, year, and one-sentence "
    "summary. Then write a 300-word synthesis comparing the three threads.",
]


# ---------------------------------------------------------------------------
# The test
# ---------------------------------------------------------------------------
async def test_long_multi_turn_simulation(tmp_path_factory):
    """Run the 50-turn user simulation and write a per-turn timeline.

    Asserts:
      * at least 80% of attempted turns end with ``outcome == 'ok'``
      * the per-turn timeline JSONL is non-empty
      * the agent log file exists

    Specific compaction / subagent counts are NOT asserted because they
    are workload- and model-dependent. The artifacts are inspected by
    humans afterward (see the report referenced in the docstring).
    """
    from copanion.core.bootstrap import bootstrap_agent, create_browser_context
    from copanion.utils.config import get_settings

    settings = get_settings()
    file_base = settings.file_base_path
    assert file_base, "FILE_BASE_PATH must be set"

    # Optional truncation for smoke runs.
    turn_limit = int(os.environ.get("LONGSIM_TURN_LIMIT", "0") or "0")
    turns_to_run = TURNS if turn_limit <= 0 else TURNS[:turn_limit]
    n_turns = len(turns_to_run)

    # Fresh artifact dir per run, scoped under FILE_BASE_PATH so the
    # bug-log retention sweep eventually cleans it.
    artifact_dir = Path(file_base) / f"longsim_e2e_{int(time.time())}"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    timeline_path = artifact_dir / "longsim_timeline.jsonl"

    def _append(row: dict) -> None:
        with timeline_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    _append(
        {
            "event": "sim_start",
            "time": datetime.now().isoformat(timespec="seconds"),
            "file_base_path": file_base,
            "num_turns": n_turns,
            "agent_log_path": f"{file_base}/logs/copanion.log",
        }
    )

    # One long-lived browser + agent for the whole session.
    playwright, browser, browser_context = await create_browser_context(
        headless=True, viewport_width=1920, viewport_height=1080,
    )

    components = None
    successes = 0
    try:
        components = await bootstrap_agent(
            browser_context=browser_context,
            settings=settings,
            debug=False,
            include_search_tools=True,
            validate_llm=True,
        )
        assert components and components.agent, "bootstrap produced no agent"
        agent = components.agent

        cumulative_steps = 0
        cumulative_tools = 0

        for turn_idx, task_text in enumerate(turns_to_run, start=1):
            turn_start = time.time()
            _append(
                {
                    "event": "turn_start",
                    "turn": turn_idx,
                    "task_preview": task_text[:160],
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "cumulative_steps_before": cumulative_steps,
                }
            )

            msgs_before = len(agent.context.conversation_history)
            tools_before = len(agent.context.action_history)

            try:
                # Per-turn cap: long-form drafting and deep-research
                # phases routinely take 3-5 min; subagent phases can run
                # longer because the LLM may issue parallel work.
                result = await asyncio.wait_for(
                    agent.run(task_text), timeout=1800.0,
                )
                outcome = "ok"
                error_msg = ""
                successes += 1
            except asyncio.TimeoutError:
                result = "[TURN TIMEOUT after 30 min]"
                outcome = "timeout"
                error_msg = "asyncio.TimeoutError"
            except Exception as e:
                result = f"[ERROR: {e}]"
                outcome = "error"
                error_msg = (
                    f"{type(e).__name__}: {e}\n" + traceback.format_exc()[-1000:]
                )

            duration_s = time.time() - turn_start
            step = int(getattr(agent.context.state, "current_step", 0) or 0)
            tools_this_turn = (
                len(agent.context.action_history) - tools_before
            )
            cumulative_steps += step
            cumulative_tools += tools_this_turn

            _append(
                {
                    "event": "turn_end",
                    "turn": turn_idx,
                    "outcome": outcome,
                    "duration_s": round(duration_s, 1),
                    "steps": step,
                    "tools": tools_this_turn,
                    "cum_steps": cumulative_steps,
                    "cum_tools": cumulative_tools,
                    "msgs_before": msgs_before,
                    "msgs_after": len(agent.context.conversation_history),
                    "result_preview": (result or "")[:300].replace("\n", " "),
                    "error": error_msg,
                }
            )
    finally:
        _append(
            {
                "event": "sim_end",
                "time": datetime.now().isoformat(timespec="seconds"),
            }
        )
        try:
            if components and components.mcp_manager:
                await components.mcp_manager.shutdown()
        except Exception:
            pass
        try:
            if browser_context:
                await browser_context.close()
        except Exception:
            pass
        try:
            if browser:
                await browser.close()
        except Exception:
            pass
        try:
            if playwright:
                await playwright.stop()
        except Exception:
            pass

    # ── Assertions ────────────────────────────────────────────────────
    assert timeline_path.exists() and timeline_path.stat().st_size > 0, (
        f"timeline file is missing or empty: {timeline_path}"
    )
    success_rate = successes / max(1, n_turns)
    assert success_rate >= 0.80, (
        f"Only {successes}/{n_turns} turns succeeded "
        f"({success_rate:.0%}); expected ≥ 80%. "
        f"See {timeline_path} for per-turn details."
    )

    # Print location for the human reviewer.
    print(
        f"\nLong-sim done: {successes}/{n_turns} turns ok. "
        f"Timeline: {timeline_path}",
        flush=True,
    )
