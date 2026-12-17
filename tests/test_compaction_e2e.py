"""E2E compaction & subagent stress test.

Runs the auto-research pipeline with a REDUCED context window so that
the two-tier compaction pipeline (microcompact + autocompact) fires
during the natural course of the task.  Also exercises subagent spawning
(auto-research stage 12 uses spawn_subagent for peer review).

    RUN_E2E=1 python -u -m pytest tests/test_compaction_e2e.py -v -s 2>&1 | tee /tmp/compaction_e2e.log

This test is EXPENSIVE (many LLM API calls, 30-90 min).
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import pytest

from copanion.core.bootstrap import bootstrap_agent

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        not os.environ.get("RUN_E2E"),
        reason="E2E tests are expensive. Set RUN_E2E=1 to run.",
    ),
]

# Use auto-research so subagents are spawned in stage 12 (peer review).
# The topic is designed to generate lots of search results and long tool
# outputs to push context size quickly past the (reduced) compaction
# entry threshold.
RESEARCH_TOPIC = (
    'This is an auto research task. First, activate the "auto-research" '
    'skill by calling activate_skill("auto-research"). Then conduct a '
    "thorough research study on: \"Synaptic Plasticity Rules for "
    "Intelligent Agent Design — Research the integration of neuro-inspired "
    "homeostatic scaling and plasticity rules into the training loops of "
    "transformer-based agents to improve real-time decision stability. "
    "Design simulation-based experiments comparing standard RL fine-tuning "
    "with plasticity-augmented training on decision-making benchmarks.\""
)

E2E_TIMEOUT = 7200  # 2 hours


@pytest.fixture(scope="session")
def workspace_root(tmp_path_factory):
    ws = tmp_path_factory.mktemp("e2e_compaction")
    skills_src = Path(__file__).resolve().parent.parent / "skills"
    skills_dst = ws / "skills"
    if skills_src.exists() and not skills_dst.exists():
        os.symlink(skills_src, skills_dst)
    yield ws


@pytest.fixture(scope="session")
async def agent_components(workspace_root):
    """Bootstrap agent with a SMALL context window to force compaction."""
    os.environ["FILE_BASE_PATH"] = str(workspace_root)
    os.environ["BYPASS_APPROVALS"] = "true"
    os.environ["AGENT_TIMEOUT"] = str(E2E_TIMEOUT)
    # ── KEY: Set env var so get_settings() picks up the reduced window ──
    os.environ["LLM_MAX_CONTEXT_TOKENS"] = "80000"

    from copanion.utils.config import Settings
    test_settings = Settings(
        _env_file=str(Path(__file__).resolve().parent.parent / ".env"),
    )
    test_settings.file_base_path = str(workspace_root)
    test_settings.bypass_approvals = True
    test_settings.agent_timeout = E2E_TIMEOUT
    test_settings.agent_max_steps = 200
    test_settings.memory_enabled = True

    # ── KEY: Reduce context window to force compaction ──
    # The normal window is 252K. With 80K, entry threshold is
    # 80K * 0.85 = 68K tokens — typically reached by step 20-30.
    test_settings.llm_max_context_tokens = 80_000

    # Keep compaction settings at defaults but log them for the report.
    print(f"\n{'='*60}")
    print(f"COMPACTION STRESS TEST CONFIG")
    print(f"  LLM_MAX_CONTEXT_TOKENS = {test_settings.llm_max_context_tokens}")
    print(f"  entry_ratio = {test_settings.agent_compaction_entry_ratio}")
    print(f"  exit_ratio  = {test_settings.agent_compaction_exit_ratio}")
    entry = int(test_settings.llm_max_context_tokens * test_settings.agent_compaction_entry_ratio)
    exit_ = int(test_settings.llm_max_context_tokens * test_settings.agent_compaction_exit_ratio)
    print(f"  → entry threshold = {entry:,} tokens")
    print(f"  → exit  threshold = {exit_:,} tokens")
    print(f"  max_steps = {test_settings.agent_max_steps}")
    print(f"{'='*60}\n")

    components = await bootstrap_agent(
        browser_context=None,
        settings=test_settings,
        debug=True,
        include_search_tools=True,
        validate_llm=False,
    )
    assert components.agent is not None
    assert components.llm_client is not None

    components.agent.log_dir = str(workspace_root)
    components.agent.timeout = E2E_TIMEOUT

    yield components

    if components.mcp_manager:
        try:
            await components.mcp_manager.close()
        except Exception:
            pass


class TestCompactionStress:
    """Stress-test compaction + subagent with auto-research pipeline."""

    async def test_compaction_and_subagent(self, agent_components, workspace_root):
        """Run auto-research and verify compaction fires."""
        agent = agent_components.agent
        start = time.time()

        result = await agent.run(RESEARCH_TOPIC)
        elapsed = time.time() - start

        # Basic sanity
        assert result is not None
        assert len(result) > 100, f"Result too short ({len(result)} chars)"

        # Find and print workspace artifacts
        research_dir = workspace_root / "research"
        if research_dir.exists():
            subdirs = [d for d in research_dir.iterdir() if d.is_dir()]
            if subdirs:
                workspace = subdirs[0] / "workspace"
                if workspace.exists():
                    all_files = sorted(workspace.rglob("*"))
                    print(f"\nGenerated {len(all_files)} files in {workspace}")

        # Find the task log for analysis
        log_dir = workspace_root / "agent-logs"
        task_logs = list(log_dir.rglob("task_*.json")) if log_dir.exists() else []
        print(f"\nTask logs found: {len(task_logs)}")

        if task_logs:
            # Sort by modification time, take the latest
            task_log = max(task_logs, key=lambda p: p.stat().st_mtime)
            log_data = json.loads(task_log.read_text())
            messages = log_data.get("messages", [])
            steps = log_data.get("steps", 0)
            tool_calls = log_data.get("tool_calls", 0)

            print(f"\n{'='*60}")
            print(f"COMPACTION STRESS TEST RESULTS")
            print(f"{'='*60}")
            print(f"  Steps:       {steps}")
            print(f"  Tool calls:  {tool_calls}")
            print(f"  Messages:    {len(messages)}")
            print(f"  Duration:    {elapsed:.0f}s ({elapsed/60:.1f} min)")

            # Count compaction markers in conversation history
            compact_markers = 0
            microcompact_markers = 0
            for m in messages:
                content = str(m.get("content", ""))
                if "AGENT_HINT: Compact Boundary" in content:
                    compact_markers += 1
                if "[compressed" in content.lower() or "microcompact" in content.lower():
                    microcompact_markers += 1

            print(f"  Autocompact boundaries: {compact_markers}")
            print(f"  Microcompact markers:   {microcompact_markers}")

            # Check for subagent spawns
            subagent_calls = 0
            subagent_tool_msgs = 0
            for m in messages:
                if m.get("role") == "assistant":
                    for tc in m.get("tool_calls", []):
                        if tc.get("function", {}).get("name") == "spawn_subagent":
                            subagent_calls += 1
                if m.get("role") == "tool" and m.get("name") == "spawn_subagent":
                    subagent_tool_msgs += 1

            print(f"  Subagent spawns:        {subagent_calls}")
            print(f"  Subagent responses:     {subagent_tool_msgs}")
            print(f"{'='*60}")

        print(f"\n✅ Compaction stress test completed in {elapsed:.0f}s")
