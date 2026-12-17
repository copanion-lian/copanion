"""End-to-end smoke test for the auto-research pipeline.

Runs the full 14-stage pipeline on a narrow, well-studied topic with real
LLM calls, real tool execution, and real artifact generation. Uses the
BYPASS_APPROVALS setting to skip human-in-the-loop gates.

This test is EXPENSIVE (LLM API calls, network access, GPU optional) and
SLOW (may take 30-90 minutes). It is gated behind the ``e2e`` pytest marker
and will NOT run in normal CI. Run explicitly with:

    pytest tests/test_auto_research_e2e.py -v -s --timeout=7200

Requirements:
    - Valid LLM API key in .env (OPENAI_API_KEY or EntraID auth)
    - S2_API_KEY or OPENALEX_EMAIL in .env (for academic_search)
    - BYPASS_APPROVALS=true in .env
    - Network access (for web search, academic search, BibTeX fetching)
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from copanion.core.bootstrap import bootstrap_agent
from copanion.utils.config import get_settings

# ---------------------------------------------------------------------------
# Marker: skip unless explicitly requested via ``-m e2e`` or RUN_E2E=1
# ---------------------------------------------------------------------------
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        not os.environ.get("RUN_E2E"),
        reason="E2E tests are expensive. Set RUN_E2E=1 to run.",
    ),
]


# ---------------------------------------------------------------------------
# The research topic — narrow enough to finish in reasonable time,
# well-studied enough that literature search will succeed.
# ---------------------------------------------------------------------------
RESEARCH_TOPIC = (
    "Write a research paper investigating whether entropy-regularized "
    "attention mechanisms improve node classification accuracy in graph "
    "neural networks compared to standard GAT attention on the Cora "
    "citation benchmark."
)

# How long to wait before giving up (seconds)
E2E_TIMEOUT = 7200  # 2 hours


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def workspace_root(tmp_path_factory):
    """Create a temporary FILE_BASE_PATH for the E2E run."""
    ws = tmp_path_factory.mktemp("e2e_research")
    # Create the skills symlink so the agent can find skill files
    skills_src = Path(__file__).resolve().parent.parent / "skills"
    skills_dst = ws / "skills"
    if skills_src.exists() and not skills_dst.exists():
        os.symlink(skills_src, skills_dst)
    yield ws


@pytest.fixture(scope="session")
async def agent_components(workspace_root):
    """Bootstrap a fully-configured agent for the E2E test."""
    # Override settings for E2E
    os.environ["FILE_BASE_PATH"] = str(workspace_root)
    os.environ["BYPASS_APPROVALS"] = "true"
    os.environ["AGENT_TIMEOUT"] = str(E2E_TIMEOUT)

    # Re-read settings with overrides
    get_settings.cache_clear() if hasattr(get_settings, "cache_clear") else None
    # Force fresh settings
    from copanion.utils.config import Settings
    test_settings = Settings(
        _env_file=str(Path(__file__).resolve().parent.parent / ".env"),
    )
    # Apply our overrides
    test_settings.file_base_path = str(workspace_root)
    test_settings.bypass_approvals = True
    test_settings.agent_timeout = E2E_TIMEOUT
    test_settings.agent_max_steps = 2000
    test_settings.memory_enabled = False  # Skip memory for E2E speed

    components = await bootstrap_agent(
        browser_context=None,
        settings=test_settings,
        debug=True,
        include_search_tools=True,
        validate_llm=False,  # Skip validation — we trust .env is correct
    )

    assert components.agent is not None, "Agent failed to initialize"
    assert components.llm_client is not None, "LLM client failed to initialize"

    # Set a generous log_dir so FILE_BASE_PATH resolves in prompts
    components.agent.log_dir = str(workspace_root)
    components.agent.timeout = E2E_TIMEOUT
    # Allow more self-reflection attempts so the agent doesn't give up
    # before completing paper-writing stages (11-14)
    components.agent.max_reflections = 4

    yield components

    # Cleanup MCP if present
    if components.mcp_manager:
        try:
            await components.mcp_manager.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# The E2E test
# ---------------------------------------------------------------------------

class TestAutoResearchE2E:
    """Full 14-stage E2E smoke test."""

    @pytest.fixture(autouse=True)
    def _set_timeout(self):
        """Record start time for manual timeout tracking."""
        self._start = time.time()

    async def test_full_pipeline(self, agent_components, workspace_root):
        """Run the full auto-research pipeline and verify artifacts."""
        agent = agent_components.agent

        # Construct the task: activate auto-research, then give the topic
        # Be explicit about all 14 stages, including rendered-PDF review.
        task = (
            'First, activate the "auto-research" skill by calling '
            'activate_skill("auto-research"). Then execute the COMPLETE '
            "research pipeline — all 14 stages — for the following topic. "
            "You MUST complete stages 11-14 (paper drafting, review, LaTeX "
            "export, and presentation review) even if experiment results are partial. Use "
            "whatever results you have. Do NOT skip or mark any stage as "
            '"skipped".\n\n'
            f"Topic: {RESEARCH_TOPIC}"
        )

        # Run the agent
        result = await agent.run(task)

        # The agent should have produced a non-empty result
        assert result is not None
        assert len(result) > 100, f"Result too short ({len(result)} chars) — likely failed early"

        # --- Verify workspace artifacts ---
        ws = workspace_root
        # Find the research subdirectory (topic slug)
        research_dir = ws / "research"
        if not research_dir.exists():
            # The agent might have created it directly under workspace_root
            # Search for key artifacts anywhere under ws
            research_dirs = list(ws.rglob("goal.md"))
            assert research_dirs, (
                f"No goal.md found anywhere under {ws}. "
                f"Contents: {list(ws.rglob('*'))[:50]}"
            )
            research_dir = research_dirs[0].parent
        else:
            # Find the topic subdirectory
            subdirs = [d for d in research_dir.iterdir() if d.is_dir()]
            assert subdirs, f"No topic directory found under {research_dir}"
            research_dir = subdirs[0]

        print(f"\n{'='*60}")
        print(f"Research workspace: {research_dir}")
        print(f"{'='*60}")

        # List all generated files
        all_files = sorted(research_dir.rglob("*"))
        print(f"\nGenerated {len(all_files)} files:")
        for f in all_files:
            rel = f.relative_to(research_dir)
            size = f.stat().st_size if f.is_file() else 0
            print(f"  {'[DIR]' if f.is_dir() else f'{size:>8}B'} {rel}")

        # --- Stage 1: Topic Init ---
        self._check_artifact(research_dir, "goal.md", "Stage 1", min_size=100)

        # --- Stage 2: Problem Decompose ---
        self._check_artifact(research_dir, "problem_tree.md", "Stage 2", min_size=100)

        # --- Stage 3: Literature Search ---
        self._check_artifact(
            research_dir, "literature/candidates.md", "Stage 3", min_size=500
        )

        # --- Stage 4: Literature Screen ---
        self._check_artifact(
            research_dir, "literature/candidates.md", "Stage 4", min_size=200
        )
        self._check_artifact(research_dir, "synthesis.md", "Stage 4", min_size=200)
        # hypotheses.md is sometimes merged into synthesis.md or problem_tree.md
        if not self._check_artifact_soft(
            research_dir, "hypotheses.md", "Stage 4", min_size=100
        ):
            print("  ⚠ Stage 4: hypotheses.md missing (may be merged into synthesis.md)")

        # --- Stage 5: Novelty Check ---
        self._check_artifact(
            research_dir, "novelty_check.md", "Stage 5", min_size=100
        )

        # --- Stage 6: Method Design ---
        self._check_artifact(
            research_dir, "method/design.md", "Stage 6", min_size=200
        )

        # --- Stage 7: Experiment Design ---
        self._check_artifact(
            research_dir, "experiment/plan.md", "Stage 7", min_size=200
        )

        # --- Stage 8: Code Generation ---
        self._check_artifact(
            research_dir, "experiment/experiment.py", "Stage 8", min_size=100
        )

        # --- Stage 9: Experiment Run ---
        # results.md may be at correct path or in a nested duplicate path
        # (LLM-generated code sometimes hardcodes wrong relative paths)
        self._check_artifact(
            research_dir, "experiment/results.md", "Stage 9", min_size=50
        )

        # --- Stage 10: Result Analysis ---
        self._check_artifact(research_dir, "analysis.md", "Stage 10", min_size=100)

        # --- Stages 11-14: Paper writing and presentation review ---
        # The LLM sometimes writes files to flat paths instead of subdirs,
        # e.g. paper.md instead of paper/draft.md
        paper_warnings = []

        draft_found = self._find_artifact_multi(
            research_dir, ["paper/main.tex", "paper.md", "draft.md"]
        )
        if draft_found:
            print(f"  ✓ Stage 11: draft found at {draft_found.relative_to(research_dir)}")
        else:
            paper_warnings.append("Stage 11: paper draft missing")

        revised_found = self._find_artifact_multi(
            research_dir, ["paper/main.tex", "paper_revised.md", "revised.md"]
        )
        if revised_found:
            print(f"  ✓ Stage 12: revised found at {revised_found.relative_to(research_dir)}")
        else:
            paper_warnings.append("Stage 12: revised paper missing")

        tex_found = self._find_artifact_multi(
            research_dir, ["paper/paper.tex", "paper.tex"]
        )
        if tex_found:
            print(f"  ✓ Stage 13: LaTeX found at {tex_found.relative_to(research_dir)}")
        else:
            paper_warnings.append("Stage 13: LaTeX file missing")

        bib_found = self._find_artifact_multi(
            research_dir, ["paper/references.bib", "references.bib"]
        )
        if bib_found:
            print(f"  ✓ Stage 13: BibTeX found at {bib_found.relative_to(research_dir)}")
        else:
            paper_warnings.append("Stage 13: BibTeX file missing")

        presentation_review = research_dir / "LSM/pdf_review/latest.json"
        assert presentation_review.is_file(), "Stage 14: presentation review missing"
        validator = (
            Path(__file__).resolve().parent.parent
            / "skills/research-presentation-review/scripts/validate_completion.py"
        )
        review_result = subprocess.run(
            [sys.executable, str(validator), str(research_dir)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert review_result.returncode == 0, (
            "Stage 14 did not produce a current-digest presentation PASS: "
            + review_result.stdout
            + review_result.stderr
        )
        print("  ✓ Stage 14: current-digest presentation review PASS")

        # --- Quality checks on content (only if files exist) ---
        if draft_found:
            draft = draft_found.read_text()
            if "[source:" not in draft:
                paper_warnings.append("draft missing [source:] tags")

        if revised_found:
            revised = revised_found.read_text()
            if "[source:" in revised:
                print("  ⚠ revised paper still contains [source:] tags — should be stripped")

        if tex_found:
            tex = tex_found.read_text()
            assert "\\begin{document}" in tex or "\\documentclass" in tex, \
                "paper.tex doesn't look like valid LaTeX"

        if bib_found:
            bib = bib_found.read_text()
            assert "@" in bib, "references.bib has no BibTeX entries"

        # --- Exploration audit: prove the LSM iterative-science contract held ---
        # (propose → verify → iterate-or-justify on failure). With the progress
        # gates in place, a real run must NOT read as NOT_EXPLORED (a rubber-stamp
        # accept with no metrics, or a falsified hypothesis left unresolved).
        import sys as _sys
        _scripts = str(Path(__file__).resolve().parent.parent /
                       "skills" / "auto-research" / "scripts")
        if _scripts not in _sys.path:
            _sys.path.insert(0, _scripts)
        try:
            import lsm_audit
            exploration = lsm_audit.audit(str(research_dir))
            print(f"\nExploration audit: verdict={exploration['verdict']}")
            print(f"  signals: {exploration.get('signals')}")
            print(f"  metrics: {exploration.get('metrics')}")
            print(f"  reason : {exploration.get('reason')}")
            assert exploration["verdict"] != "NOT_EXPLORED", (
                "LSM exploration audit reads NOT_EXPLORED — the run rubber-stamped "
                "an accept with no metrics/results, or left a falsified hypothesis "
                f"unresolved. Reason: {exploration.get('reason')}"
            )
            if exploration["verdict"] == "WEAK":
                print("  ⚠ Exploration WEAK: verified but alternatives not "
                      "demonstrated (legitimate if the first hypothesis held).")
        except ImportError:
            print("  ⚠ lsm_audit not importable; skipping exploration audit")

        elapsed = time.time() - self._start
        print(f"\n{'='*60}")
        if paper_warnings:
            print(f"E2E test completed in {elapsed/60:.1f} minutes with WARNINGS:")
            for w in paper_warnings:
                print(f"  ⚠ {w}")
            # Fail if ALL paper stages were skipped (none produced)
            assert not all(
                w.startswith("Stage 11") or w.startswith("Stage 12")
                or w.startswith("Stage 13") or w.startswith("Stage 14")
                for w in paper_warnings
            ) or len(paper_warnings) < 4, (
                f"Agent skipped ALL paper-writing stages (11-14). "
                f"Warnings: {paper_warnings}"
            )
        else:
            print(f"E2E test PASSED in {elapsed/60:.1f} minutes")
        print(f"{'='*60}")

    @staticmethod
    def _find_artifact(research_dir: Path, relative_path: str) -> Path | None:
        """Find an artifact at the expected path or via rglob fallback."""
        path = research_dir / relative_path
        if path.exists():
            return path
        # Fallback: LLM-generated code sometimes writes to a nested duplicate path
        filename = Path(relative_path).name
        candidates = list(research_dir.rglob(filename))
        if candidates:
            # Prefer the shortest path (closest to expected location)
            candidates.sort(key=lambda p: len(p.parts))
            return candidates[0]
        return None

    @staticmethod
    def _find_artifact_multi(
        research_dir: Path, candidates: list[str]
    ) -> Path | None:
        """Try multiple possible relative paths / filenames for an artifact."""
        for rel_path in candidates:
            found = TestAutoResearchE2E._find_artifact(research_dir, rel_path)
            if found:
                return found
        return None

    @staticmethod
    def _check_artifact(
        research_dir: Path, relative_path: str, stage: str, min_size: int = 0
    ):
        """Assert that a research artifact exists and meets minimum size."""
        path = TestAutoResearchE2E._find_artifact(research_dir, relative_path)
        expected = research_dir / relative_path
        assert path is not None, (
            f"{stage}: Expected artifact missing: {relative_path}\n"
            f"  Looked in: {research_dir}\n"
            f"  Existing files: {[str(f.relative_to(research_dir)) for f in research_dir.rglob('*') if f.is_file()][:20]}"
        )
        if path != expected:
            print(f"  ⚠ {stage}: {relative_path} found at alternate path: {path.relative_to(research_dir)}")
        if path.is_file():
            size = path.stat().st_size
            assert size >= min_size, (
                f"{stage}: Artifact {relative_path} too small "
                f"({size}B < {min_size}B minimum)"
            )
            print(f"  ✓ {stage}: {relative_path} ({size}B)")

    @staticmethod
    def _check_artifact_soft(
        research_dir: Path, relative_path: str, stage: str, min_size: int = 0
    ) -> bool:
        """Check an artifact with soft failure (returns False instead of asserting)."""
        path = TestAutoResearchE2E._find_artifact(research_dir, relative_path)
        if path is None:
            print(f"  ✗ {stage}: {relative_path} MISSING")
            return False
        expected = research_dir / relative_path
        if path != expected:
            print(f"  ⚠ {stage}: {relative_path} found at alternate path: {path.relative_to(research_dir)}")
        if path.is_file():
            size = path.stat().st_size
            if size < min_size:
                print(f"  ✗ {stage}: {relative_path} too small ({size}B < {min_size}B)")
                return False
            print(f"  ✓ {stage}: {relative_path} ({size}B)")
        return True
