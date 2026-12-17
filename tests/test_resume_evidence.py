"""Tests for the LLM-judged resume protocol.

These tests cover the design fix where ``completion_evidence`` no
longer auto-marks a stage as visited. Instead, the framework only
exposes per-stage evidence file metadata via ``get_evidence_hints``
and lets the agent (an LLM) read each artifact and decide.

Realistic scenario simulated:

* A 4-stage pipeline ``01-init / 02-search / 03-draft / 04-export``.
* A previous run of the agent finished stages 01 and 02 cleanly,
  started 03, and was killed mid-write — so ``draft.md`` exists but
  contains only ~120 bytes of an Abstract stub. Stage 04 never ran.
* A new process boots up. Without explicit ``mark_stages_completed``
  calls, NO stage is auto-marked complete (the half-written
  ``draft.md`` no longer fools the framework).
* ``get_evidence_hints`` surfaces the disk artifacts so an LLM agent
  can read them, judge, and call ``mark_stages_completed`` for
  the truly-finished stages only.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import Skill, SkillMetadata


# ---------------------------------------------------------------------------
# Fixtures: four-stage pipeline + workspace with partial artifacts
# ---------------------------------------------------------------------------


PIPELINE_STAGES = [
    ("01-init", ["topic.md"]),
    ("02-search", ["candidates.md"]),
    ("03-draft", ["paper/draft.md"]),
    ("04-export", ["deliverables/paper.pdf"]),
]


@pytest.fixture
def mock_agent():
    """Minimal agent stub good enough for the executor."""
    agent = MagicMock()
    agent.context = MagicMock()
    return agent


@pytest.fixture
def pipeline_executor(tmp_path: Path, mock_agent):
    """Build an executor wired up with four numbered stage sub-skills
    sharing a single parent path, plus a bound workspace."""
    skill_dir = tmp_path / "auto-research-fake"
    skill_dir.mkdir()

    skills: dict[str, Skill] = {}
    for name, evidence in PIPELINE_STAGES:
        skills[name] = Skill(
            path=skill_dir,
            metadata=SkillMetadata(
                name=name,
                description=f"stage {name}",
                completion_evidence=evidence,
            ),
            instructions=f"# {name}",
        )

    registry = MagicMock()
    registry.list_skills.return_value = [n for n, _ in PIPELINE_STAGES]
    registry.get.side_effect = lambda n: skills.get(n)

    executor = SkillExecutor(agent=mock_agent, registry=registry)
    executor._last_skill_path = skill_dir
    executor._last_skill_family_key = executor._family_key_for(skills["01-init"])

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # Bind workspace using the same private channel the executor uses
    # internally. We avoid touching public API to keep the test
    # focused on the resume logic.
    executor._current_workspace_key = str(workspace)
    return executor, workspace, skills


def _seed_partial_workspace(workspace: Path) -> None:
    """Simulate the on-disk state of an interrupted prior run.

    Stages 01 and 02 wrote substantive files. Stage 03 was killed
    after writing ~120 bytes (an abstract stub). Stage 04 never ran.
    """
    (workspace / "topic.md").write_text(
        "# Topic\n\n" + "Real topic content.\n" * 40
    )
    (workspace / "candidates.md").write_text(
        "# Candidates\n\n"
        + "\n".join(f"### Paper {i}\n" for i in range(50))
    )
    (workspace / "paper").mkdir()
    (workspace / "paper" / "draft.md").write_text(
        "# Draft\n\n## Abstract\nWe study X. (interrupted mid-write)\n"
    )
    # No deliverables/paper.pdf — stage 04 never ran.


# ---------------------------------------------------------------------------
# Resume-protocol tests
# ---------------------------------------------------------------------------


class TestResumeWithoutAutoMark:
    """The framework MUST NOT auto-mark stages as complete based on
    file existence alone."""

    def test_unvisited_includes_all_stages_when_only_files_exist(
        self, pipeline_executor
    ):
        """Fresh process + partial workspace: nothing was activated
        in this session, so every stage is reported as unvisited.

        Before the fix, stages 01/02/03 would have been auto-marked
        visited because their evidence files exist — including the
        half-written 03-draft. After the fix, the evidence-based
        short-circuit is gone, so the agent sees the full pipeline
        and is forced to make an explicit resume decision.
        """
        executor, workspace, _ = pipeline_executor
        _seed_partial_workspace(workspace)

        unvisited = executor.get_unvisited_stages()

        assert unvisited == [
            "01-init",
            "02-search",
            "03-draft",
            "04-export",
        ], (
            "Evidence files must NOT auto-mark stages as visited; "
            "the agent must inspect content and call mark_stages_completed."
        )

    def test_evidence_hints_surface_existing_artifacts(self, pipeline_executor):
        """``get_evidence_hints`` is the new informational channel:
        it tells the agent which artifacts exist, with sizes, so the
        LLM can decide whether each one is complete or partial."""
        executor, workspace, _ = pipeline_executor
        _seed_partial_workspace(workspace)

        hints = executor.get_evidence_hints()

        # Every stage with declared evidence shows up.
        assert set(hints.keys()) == {"01-init", "02-search", "03-draft", "04-export"}

        # Stages 01-03 have artifacts on disk.
        for stage in ("01-init", "02-search", "03-draft"):
            entries = hints[stage]
            assert any(e["exists"] for e in entries), (
                f"expected at least one existing artifact for {stage}"
            )

        # Stage 04 has no artifact.
        assert all(not e["exists"] for e in hints["04-export"])

        # Sizes are surfaced so the LLM can spot suspiciously small files.
        draft_entry = next(e for e in hints["03-draft"] if e["exists"])
        assert draft_entry["size"] < 200, (
            "this fixture deliberately writes a tiny stub draft "
            "so the LLM has a clear signal to re-do stage 03"
        )

    def test_llm_judged_resume_marks_complete_stages_only(
        self, pipeline_executor
    ):
        """Simulate the agent's decision after reading each artifact:

        * topic.md and candidates.md look complete → mark 01 and 02 done.
        * draft.md is a 120-byte stub → DO NOT mark 03 done.
        * paper.pdf is missing → DO NOT mark 04 done.

        After this explicit decision, ``get_unvisited_stages`` must
        contain exactly the stages still requiring work (03 and 04).
        """
        executor, workspace, _ = pipeline_executor
        _seed_partial_workspace(workspace)

        # The agent inspects evidence_hints, reads files, and then
        # marks ONLY the genuinely-complete stages.
        newly = executor.mark_stages_completed(
            ["01-init", "02-search"],
            evidence=(
                "topic.md is 880 B with full topic content; "
                "candidates.md lists 50 papers — both look complete. "
                "draft.md is only 60 B (abstract stub) — leaving for redo."
            ),
        )
        assert set(newly) == {"01-init", "02-search"}

        unvisited = executor.get_unvisited_stages()
        assert unvisited == ["03-draft", "04-export"], (
            "the partial draft.md must remain in unvisited so the "
            "agent re-runs stage 03 to finish it"
        )

    def test_marking_partial_stage_is_caller_responsibility(
        self, pipeline_executor
    ):
        """If the agent (incorrectly) marks the partial draft stage as
        done, ``mark_stages_completed`` accepts it — the framework
        doesn't second-guess the LLM. This test pins down the
        contract: the burden of judgment is on the agent, and the
        protocol depends on the resume-hint nudging the agent to read
        before marking.

        The complementary safeguard (the agent NOT calling
        mark_stages_completed on partial work) is enforced via the
        agent-side resume hint and SKILL.md guidance, not via
        executor-side heuristics.
        """
        executor, workspace, _ = pipeline_executor
        _seed_partial_workspace(workspace)

        newly = executor.mark_stages_completed(["03-draft"], evidence="explicit")
        assert "03-draft" in newly
        # Once explicitly marked, it leaves the unvisited set.
        assert "03-draft" not in executor.get_unvisited_stages()

    def test_user_redo_request_skips_marking_complete_stage(
        self, pipeline_executor
    ):
        """User says: "redo stage 03 even though draft.md looks complete".

        The agent must omit stage 03 from `mark_stages_completed`
        despite the artifact being well-formed, so the executor still
        treats stage 03 as unvisited and the agent can re-activate it
        and produce a fresh artifact. This is the redo / consolidate
        scenario — the user's instruction overrides artifact-based
        completion.
        """
        executor, workspace, _ = pipeline_executor
        # Seed a *fully-formed* draft to make the point: even when the
        # artifact would pass a quality check, the user's "redo" wish
        # must win.
        (workspace / "topic.md").write_text("# Topic\n" + "ok " * 200)
        (workspace / "candidates.md").write_text(
            "# Candidates\n" + "\n".join(f"### Paper {i}" for i in range(60))
        )
        (workspace / "paper").mkdir()
        (workspace / "paper" / "draft.md").write_text(
            "# Title\n\n## Abstract\n" + ("Polished prose. " * 600)
        )

        # Agent mirrors the user's instruction: mark earlier stages
        # complete and DELIBERATELY omit stage 03 so it can be redone.
        newly = executor.mark_stages_completed(
            ["01-init", "02-search"],
            evidence=(
                "User asked to redo stage 03 even though paper/draft.md "
                "looks substantive (~3 KB of polished prose). Marking "
                "01-init and 02-search complete; leaving 03-draft and "
                "04-export for fresh execution per user's instruction."
            ),
        )
        assert set(newly) == {"01-init", "02-search"}

        unvisited = executor.get_unvisited_stages()
        assert "03-draft" in unvisited, (
            "stage 03 must remain unvisited so the agent can re-run it "
            "as the user requested, regardless of artifact completeness"
        )
        assert "04-export" in unvisited
        assert "01-init" not in unvisited
        assert "02-search" not in unvisited


class TestEvidenceHintsEdgeCases:
    """Edge cases that should not regress."""

    def test_no_workspace_returns_empty(self, pipeline_executor):
        executor, _workspace, _ = pipeline_executor
        # Simulate the "no workspace bound" state.
        from copanion.skills.executor import _SESSION_WORKSPACE_KEY

        executor._current_workspace_key = _SESSION_WORKSPACE_KEY
        assert executor.get_evidence_hints() == {}

    def test_stage_without_evidence_declaration_is_omitted(
        self, tmp_path: Path, mock_agent
    ):
        """Stages whose frontmatter has no ``completion_evidence`` are
        excluded from the hint payload — there's nothing to show."""
        skill_dir = tmp_path / "pipeline"
        skill_dir.mkdir()
        skill_with = Skill(
            path=skill_dir,
            metadata=SkillMetadata(
                name="01-init",
                description="",
                completion_evidence=["topic.md"],
            ),
            instructions="",
        )
        skill_without = Skill(
            path=skill_dir,
            metadata=SkillMetadata(name="02-misc", description=""),
            instructions="",
        )
        registry = MagicMock()
        registry.list_skills.return_value = ["01-init", "02-misc"]
        registry.get.side_effect = lambda n: {
            "01-init": skill_with,
            "02-misc": skill_without,
        }.get(n)

        executor = SkillExecutor(agent=mock_agent, registry=registry)
        executor._last_skill_path = skill_dir
        executor._last_skill_family_key = executor._family_key_for(skill_with)
        workspace = tmp_path / "ws"
        workspace.mkdir()
        executor._current_workspace_key = str(workspace)
        (workspace / "topic.md").write_text("ok")

        hints = executor.get_evidence_hints()
        assert "02-misc" not in hints
        assert "01-init" in hints
